"""Stateful Steamworks IPC loopback TCP proxy (`127.0.0.1:57343`) with sentinel PID & reconnect replay.

Why this exists:
  Steam games load `steamclient.so`, which connects over loopback TCP to the Steam
  client's `CCrossProcessPipe` server (`127.0.0.1:57343`) and registers `getpid()`
  in handshake frame `0x09`.

  Two conflicting constraints occur across CRIU suspend/resume:
    1. If the game reports its real host PID, Steam sees that PID vanish during
       `criu dump`, stops counting playtime, AND closes its server end of
       `127.0.0.1:57343` — causing `steamclient.so` to hit `Fatal assert;
       application exiting` (`EPIPE`) immediately on resume.
    2. If the game runs in a PID namespace and reports `ns PID 2` directly to Steam,
       Steam tracks host PID 2 (`[kthreadd]`), which never exits — so Steam keeps
       showing "Playing" and racking up fake playtime while suspended (and even
       after quitting!).

  `SteamIpcProxy` solves BOTH cleanly on stock read-only SteamOS:
    - Redirects the game's `connect(127.0.0.1:57343)` to our local proxy port via
      the tiny `LD_PRELOAD` shim `libsqr_steam_shim.so`.
    - Spawns a lightweight host-PID sentinel (`sleep infinity`, ~400 KiB RAM) and
      rewrites handshake frame `0x09` so Steam tracks the sentinel's real host PID.
    - Records the deterministic Steamworks session setup frames (`0x09` handshake,
      `0x03` ConnectToGlobalUser, `0x01` SetAppId & RegisterInterfaceVersion).
    - On SUSPEND: keeps the client-facing loopback TCP socket OPEN (so CRIU
      `--tcp-established` checkpoints/restores it with zero `EPIPE`), while closing
      the upstream connection to real Steam and terminating the sentinel -> Steam
      immediately marks the game "Not Playing" (0 fake playtime, Cloud sync &
      switching games work!).
    - On RESUME: spawns a fresh host sentinel, opens a new upstream connection to
      real Steam (`127.0.0.1:57343`), replays the recorded setup frames with the
      new sentinel PID (~30-80 ms), and resumes forwarding seamlessly!
    - On QUIT: client EOF immediately closes upstream and kills the sentinel ->
      Steam cleanly removes the game from its running list.
"""

from __future__ import annotations

import base64
import errno
import json
import os
import selectors
import signal
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_STEAM_IPC_PORT = 57343

# Steamworks CCrossProcessPipe binary message types (empirically captured)
_MSG_IPC_CALL = 0x01
_MSG_CALLBACK = 0x02
_MSG_CONNECT_GLOBAL_USER = 0x03
_MSG_ACK = 0x07
_MSG_HANDSHAKE = 0x09
_MSG_IPC_RETURN = 0x0B

# IClientEngine (interface 0x04) deterministic session setup RPC hashes
_FN_HASH_SET_APP_ID = bytes.fromhex("38807833")
_FN_HASH_REGISTER_INTERFACE = bytes.fromhex("19478a10")


def _recv_exact(sock: socket.socket, n: int, timeout: float = 3.0) -> Optional[bytes]:
    sock.settimeout(timeout)
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _recv_frame_blocking(sock: socket.socket, timeout: float = 3.0) -> Optional[bytes]:
    hdr = _recv_exact(sock, 4, timeout=timeout)
    if hdr is None:
        return None
    plen = struct.unpack("<I", hdr)[0]
    if plen > 64 * 1024 * 1024:
        return None
    body = _recv_exact(sock, plen, timeout=timeout)
    if body is None:
        return None
    return body


def _rewrite_handshake_pid(body: bytes, new_pid: int) -> Tuple[bytes, Optional[int]]:
    """Rewrite both uint32_le PID fields in handshake frame `0x09` (len 13).

    Wire format: `09 <u32 flags=1> <u32 pid> <u32 pid>` (13 bytes).
    Returns `(rewritten_body, original_client_pid)`.
    """
    if len(body) == 13 and body[0] == _MSG_HANDSHAKE:
        orig_pid = struct.unpack_from("<I", body, 5)[0]
        patched = body[:5] + struct.pack("<II", new_pid, new_pid)
        return patched, orig_pid
    return body, None


def _is_replayable_setup_frame(body: bytes) -> bool:
    if not body:
        return False
    mtype = body[0]
    if mtype in (_MSG_HANDSHAKE, _MSG_CONNECT_GLOBAL_USER):
        return True
    if mtype == _MSG_IPC_CALL and len(body) >= 10:
        iface = body[1]
        fn_hash = body[6:10]
        if iface == 0x04 and fn_hash in (_FN_HASH_SET_APP_ID, _FN_HASH_REGISTER_INTERFACE):
            return True
    return False


@dataclass
class _SteamChannel:
    channel_id: int
    client_sock: Optional[socket.socket]
    upstream_sock: Optional[socket.socket]
    client_rx_buf: bytearray = field(default_factory=bytearray)
    client_pid: Optional[int] = None
    setup_frames: List[bytes] = field(default_factory=list)
    seen_setup_keys: set[bytes] = field(default_factory=set)
    bytes_c2u: int = 0
    bytes_u2c: int = 0


class SteamIpcProxy:
    """Loopback TCP proxy for Steamworks `CCrossProcessPipe` with sentinel PID lifecycle."""

    def __init__(
        self,
        upstream_host: str = "127.0.0.1",
        upstream_port: int = DEFAULT_STEAM_IPC_PORT,
        shim_path: Optional[Path] = None,
        on_external_stop: Optional[Callable[[], None]] = None,
    ) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.shim_path = shim_path or (
            Path(__file__).resolve().parents[3] / "vk_layer" / "build" / "libsqr_steam_shim.so"
        )
        self._on_external_stop = on_external_stop

        self._lock = threading.Lock()
        self._wakeup_r, self._wakeup_w = os.pipe()
        os.set_blocking(self._wakeup_r, False)
        os.set_blocking(self._wakeup_w, False)

        self._listen_sock: Optional[socket.socket] = None
        self.listen_port: int = 0
        self._channels: Dict[int, _SteamChannel] = {}
        self._next_channel_id = 1

        self._sentinel_proc: Optional[subprocess.Popen[bytes]] = None
        self._sentinel_expected_alive: bool = False
        self.sentinel_pid: int = 0

        self._paused = False
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def _wake(self) -> None:
        try:
            os.write(self._wakeup_w, b"\x01")
        except OSError:
            pass

    def _ensure_sentinel_locked(self) -> int:
        if self._sentinel_proc is not None and self._sentinel_proc.poll() is None:
            self._sentinel_expected_alive = True
            return self._sentinel_proc.pid
        proc = subprocess.Popen(
            ["/bin/sleep", "infinity"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._sentinel_proc = proc
        self._sentinel_expected_alive = True
        self.sentinel_pid = proc.pid
        return proc.pid

    def _kill_sentinel_locked(self) -> None:
        self._sentinel_expected_alive = False
        proc = self._sentinel_proc
        self._sentinel_proc = None
        self.sentinel_pid = 0
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1.5)
        except (OSError, subprocess.SubprocessError):
            pass

    def is_upstream_steam_listening(self) -> bool:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.3)
            s.connect((self.upstream_host, self.upstream_port))
            s.close()
            return True
        except OSError:
            return False

    def start(self, bind_port: int = 0) -> Dict[str, str]:
        """Start listening on an ephemeral (or explicit cold-boot) loopback port."""
        if self._running:
            return self.env_overrides()
        if not self.shim_path.is_file():
            return {}

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("127.0.0.1", int(bind_port)))
        except OSError:
            if bind_port != 0:
                srv.bind(("127.0.0.1", 0))
            else:
                raise
        self.listen_port = int(srv.getsockname()[1])
        srv.listen(16)
        srv.setblocking(False)
        self._listen_sock = srv

        self._running = True
        self._thread = threading.Thread(target=self._loop, name="SteamIpcProxy", daemon=True)
        self._thread.start()
        return self.env_overrides()

    def get_client_socket_fds(self) -> List[Tuple[int, int]]:
        """Return `[(channel_id, fileno), ...]` for all active client-facing loopback TCP sockets."""
        out: List[Tuple[int, int]] = []
        with self._lock:
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.client_sock is not None:
                    try:
                        out.append((cid, ch.client_sock.fileno()))
                    except OSError:
                        pass
        return out

    def export_state(self, tcp_snapshots_by_fd: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Serialize SteamIpcProxy state (listen port, setup frames & TCP_REPAIR info) for cold-boot resume."""
        snaps = tcp_snapshots_by_fd or {}
        channels_out: List[Dict[str, Any]] = []
        with self._lock:
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.client_sock is None:
                    continue
                try:
                    fd = ch.client_sock.fileno()
                except OSError:
                    continue
                channels_out.append(
                    {
                        "channel_id": cid,
                        "client_pid": ch.client_pid,
                        "setup_frames": [base64.b64encode(f).decode("ascii") for f in ch.setup_frames],
                        "tcp_repair": snaps.get(fd),
                    }
                )
        return {
            "listen_port": self.listen_port,
            "upstream_port": self.upstream_port,
            "channels": channels_out,
        }

    def attach_repaired_channels(
        self,
        channel_specs: List[Dict[str, Any]],
        repaired_sockets: Dict[int, socket.socket],
    ) -> int:
        """Attach reconstructed TCP_REPAIR server-side sockets into paused SteamIpcProxy before CRIU restore."""
        attached = 0
        with self._lock:
            self._paused = True
            for idx, spec in enumerate(channel_specs):
                sock = repaired_sockets.get(idx)
                if sock is None:
                    continue
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                sock.setblocking(False)
                cid = self._next_channel_id
                self._next_channel_id += 1
                frames = [base64.b64decode(s) for s in (spec.get("setup_frames") or [])]
                self._channels[cid] = _SteamChannel(
                    channel_id=cid,
                    client_sock=sock,
                    upstream_sock=None,
                    client_pid=spec.get("client_pid"),
                    setup_frames=frames,
                    seen_setup_keys=set(frames),
                )
                attached += 1
        self._wake()
        return attached

    def env_overrides(self) -> Dict[str, str]:
        if not self._running or not self.listen_port or not self.shim_path.is_file():
            return {}
        return {
            "SQR_STEAM_IPC_PROXY_PORT": str(self.listen_port),
            "SQR_STEAM_IPC_UPSTREAM_PORT": str(self.upstream_port),
            "SQR_STEAM_SHIM_PATH": str(self.shim_path),
        }

    def pause_and_disconnect_steam(self) -> int:
        """Pause client TCP reads, disconnect upstream Steam, and kill sentinel PID.

        Keeps the game-facing TCP sockets open so CRIU `--tcp-established` dumps and
        restores them with zero EPIPE, while Steam immediately removes the game from
        its active running list (zero fake playtime while suspended!).
        Returns the sentinel PID that was terminated (0 if none).
        """
        with self._lock:
            self._paused = True
            old_sentinel = self.sentinel_pid
            for ch in self._channels.values():
                if ch.upstream_sock is not None:
                    try:
                        ch.upstream_sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        ch.upstream_sock.close()
                    except OSError:
                        pass
                    ch.upstream_sock = None
            self._kill_sentinel_locked()
        self._wake()
        return old_sentinel

    def reconnect_and_resume(self) -> Tuple[int, int]:
        """Spawn a fresh sentinel PID, reconnect upstream to Steam, replay setup frames, and unpause.

        Returns `(new_sentinel_pid, reconnected_channels)`.
        """
        with self._lock:
            channels = list(self._channels.values())
            if not channels:
                self._paused = False
                self._wake()
                return (0, 0)
            new_sentinel = self._ensure_sentinel_locked()

        reconnected = 0
        for ch in channels:
            if ch.client_sock is None:
                continue
            up: Optional[socket.socket] = None
            for attempt in range(3):
                cand = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    cand.settimeout(3.0)
                    cand.connect((self.upstream_host, self.upstream_port))
                    cand.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self._replay_setup_frames(cand, ch.setup_frames, new_sentinel)
                    cand.setblocking(False)
                    up = cand
                    break
                except OSError:
                    try:
                        cand.close()
                    except OSError:
                        pass
                    if attempt < 2:
                        time.sleep(0.25)
            if up is None:
                continue
            with self._lock:
                if ch.upstream_sock is not None:
                    try:
                        ch.upstream_sock.close()
                    except OSError:
                        pass
                ch.upstream_sock = up
            reconnected += 1

        with self._lock:
            self._paused = False
        self._wake()
        return (new_sentinel, reconnected)

    def _replay_setup_frames(
        self,
        up: socket.socket,
        setup_frames: List[bytes],
        sentinel_pid: int,
    ) -> None:
        """Replay recorded Steamworks initialization frames on a fresh upstream socket."""
        for raw_body in setup_frames:
            if not raw_body:
                continue
            mtype = raw_body[0]
            body = raw_body
            if mtype == _MSG_HANDSHAKE:
                body, _ = _rewrite_handshake_pid(raw_body, sentinel_pid)
            frame = struct.pack("<I", len(body)) + body
            up.sendall(frame)

            # Read expected synchronous reply frame(s) so stream framing stays 100% aligned
            if mtype == _MSG_HANDSHAKE:
                _recv_frame_blocking(up, timeout=3.0)
            elif mtype == _MSG_CONNECT_GLOBAL_USER:
                _recv_frame_blocking(up, timeout=3.0)
            elif mtype == _MSG_IPC_CALL:
                # Some IClientEngine calls (e.g., SetAppId) emit an optional 0x07 ACK before 0x0b return
                for _ in range(4):
                    reply = _recv_frame_blocking(up, timeout=3.0)
                    if reply is None:
                        break
                    if reply and reply[0] == _MSG_IPC_RETURN:
                        break

        # Drain any immediate unsolicited callback/ACK packets before handing back to live loop
        up.settimeout(0.03)
        while True:
            try:
                hdr = up.recv(4, socket.MSG_PEEK)
                if len(hdr) < 4:
                    break
                plen = struct.unpack("<I", hdr)[0]
                if plen > 1024 * 1024:
                    break
                _recv_frame_blocking(up, timeout=0.05)
            except OSError:
                break

    def stop(self) -> None:
        self._running = False
        self._wake()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

        with self._lock:
            if self._listen_sock is not None:
                try:
                    self._listen_sock.close()
                except OSError:
                    pass
                self._listen_sock = None
            for ch in self._channels.values():
                for s in (ch.client_sock, ch.upstream_sock):
                    if s is not None:
                        try:
                            s.close()
                        except OSError:
                            pass
            self._channels.clear()
            self._kill_sentinel_locked()

        for fd in (self._wakeup_r, self._wakeup_w):
            try:
                os.close(fd)
            except OSError:
                pass

    def _loop(self) -> None:
        while self._running:
            # Detect if Steam clicked "Stop" (Steam sends SIGTERM/SIGKILL to our sentinel PID!)
            fire_stop = False
            with self._lock:
                if (
                    not self._paused
                    and self._sentinel_expected_alive
                    and self._sentinel_proc is not None
                    and self._sentinel_proc.poll() is not None
                ):
                    self._sentinel_expected_alive = False
                    self._sentinel_proc = None
                    self.sentinel_pid = 0
                    fire_stop = True
            if fire_stop and self._on_external_stop is not None:
                threading.Thread(target=self._on_external_stop, name="SteamStopHandler", daemon=True).start()

            sel = selectors.DefaultSelector()
            sel.register(self._wakeup_r, selectors.EVENT_READ, ("wake", 0))

            with self._lock:
                listen_sock = self._listen_sock
                paused = self._paused
                snap: List[Tuple[int, Optional[socket.socket], Optional[socket.socket]]] = [
                    (cid, ch.client_sock, ch.upstream_sock) for cid, ch in self._channels.items()
                ]

            if listen_sock is not None:
                sel.register(listen_sock, selectors.EVENT_READ, ("accept", 0))
            for cid, cli, up in snap:
                if cli is not None and not paused:
                    try:
                        sel.register(cli, selectors.EVENT_READ, ("client", cid))
                    except (OSError, ValueError):
                        pass
                if up is not None and not paused:
                    try:
                        sel.register(up, selectors.EVENT_READ, ("upstream", cid))
                    except (OSError, ValueError):
                        pass

            try:
                events = sel.select(timeout=0.5)
            except OSError:
                sel.close()
                continue
            sel.close()

            for key, _ in events:
                tag, cid = key.data
                if tag == "wake":
                    try:
                        while os.read(self._wakeup_r, 64):
                            pass
                    except OSError:
                        pass
                elif tag == "accept":
                    self._handle_accept()
                elif tag == "client":
                    self._handle_client_readable(cid)
                elif tag == "upstream":
                    self._handle_upstream_readable(cid)

    def _handle_accept(self) -> None:
        assert self._listen_sock is not None
        while True:
            try:
                cli, _ = self._listen_sock.accept()
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return
                return
            cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            cli.setblocking(False)

            up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                up.settimeout(3.0)
                up.connect((self.upstream_host, self.upstream_port))
                up.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                up.setblocking(False)
            except OSError:
                cli.close()
                up.close()
                continue

            with self._lock:
                self._ensure_sentinel_locked()
                cid = self._next_channel_id
                self._next_channel_id += 1
                self._channels[cid] = _SteamChannel(channel_id=cid, client_sock=cli, upstream_sock=up)

    def _handle_client_readable(self, cid: int) -> None:
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None or self._paused:
                return
            cli = ch.client_sock
            up = ch.upstream_sock
            sentinel_pid = self.sentinel_pid
        if cli is None:
            return

        try:
            chunk = cli.recv(65536)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            chunk = b""

        if not chunk:
            # Game closed its Steamworks pipe -> clean shutdown of upstream + sentinel!
            with self._lock:
                ch = self._channels.pop(cid, None)
                if ch is not None:
                    for s in (ch.client_sock, ch.upstream_sock):
                        if s is not None:
                            try:
                                s.close()
                            except OSError:
                                pass
                if not self._channels:
                    self._kill_sentinel_locked()
            return

        if up is None:
            return

        # Parse length-prefixed Steamworks frames to rewrite handshake PID & record setup frames
        ch.client_rx_buf.extend(chunk)
        out_chunks: List[bytes] = []
        buf = ch.client_rx_buf
        while len(buf) >= 4:
            plen = struct.unpack_from("<I", buf, 0)[0]
            if plen > 64 * 1024 * 1024:
                # Unexpected framing — pass raw bytes straight through
                out_chunks.append(bytes(buf))
                buf.clear()
                break
            if len(buf) < 4 + plen:
                break
            body = bytes(buf[4 : 4 + plen])
            del buf[: 4 + plen]

            if _is_replayable_setup_frame(body):
                if body not in ch.seen_setup_keys:
                    ch.seen_setup_keys.add(body)
                    ch.setup_frames.append(body)

            send_body = body
            if body and body[0] == _MSG_HANDSHAKE and sentinel_pid > 0:
                send_body, orig_pid = _rewrite_handshake_pid(body, sentinel_pid)
                if orig_pid is not None:
                    ch.client_pid = orig_pid

            out_chunks.append(struct.pack("<I", len(send_body)) + send_body)

        if not out_chunks:
            return
        payload = b"".join(out_chunks)
        try:
            up.settimeout(2.0)
            up.sendall(payload)
            ch.bytes_c2u += len(payload)
        except OSError:
            pass
        finally:
            try:
                up.setblocking(False)
            except OSError:
                pass

    def _handle_upstream_readable(self, cid: int) -> None:
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None or self._paused:
                return
            cli = ch.client_sock
            up = ch.upstream_sock
        if cli is None or up is None:
            return

        try:
            data = up.recv(65536)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            data = b""

        if not data:
            # Upstream Steam closed while not paused -> close client channel cleanly
            with self._lock:
                if self._paused:
                    return
                ch = self._channels.pop(cid, None)
                if ch is not None:
                    for s in (ch.client_sock, ch.upstream_sock):
                        if s is not None:
                            try:
                                s.close()
                            except OSError:
                                pass
                if not self._channels:
                    self._kill_sentinel_locked()
            return

        try:
            cli.settimeout(2.0)
            cli.sendall(data)
            ch.bytes_u2c += len(data)
        except OSError:
            pass
        finally:
            try:
                cli.setblocking(False)
            except OSError:
                pass
