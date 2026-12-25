"""Multi-connection stateful Unix socket proxy & GameProxyBundle for CRIU suspend/resume.

Why this exists:
  CRIU refuses to dump half of an external AF_UNIX SOCK_STREAM connection
  (Wayland, X11/XWayland, PipeWire, PulseAudio, D-Bus Session/System) unless
  declared external (`--external unix[<ino>]`) and re-attached on restore via
  `--inherit-fd fd[<N>]:socket[<ino>]` (exact 1-to-1 inode match) or reconnect.

  Real games (e.g., Stardew Valley via SDL2/OpenAL/Zink, Proton/Wine titles)
  open MULTIPLE simultaneous connections to the same upstream service (e.g.,
  2 X11 sockets, 2 PipeWire sockets, 3 D-Bus session sockets). Using Linux
  `NETLINK_SOCK_DIAG` (`UDIAG_SHOW_PEER`), each accepted proxy channel records
  its exact client-side peer socket inode so CRIU restore can re-attach every
  single connection 1-to-1 without sequence-number desynchronization.
"""

from __future__ import annotations

import array
import errno
import json
import os
import selectors
import shutil
import socket
import struct
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, List, Optional, Sequence, Tuple

_MAX_MSG_BYTES = 65536
_MAX_FDS = 128
_CMSG_SPACE = socket.CMSG_SPACE(_MAX_FDS * array.array("i").itemsize)

# Linux NETLINK_SOCK_DIAG constants for AF_UNIX peer inode discovery
_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLM_F_REQUEST = 0x0001
_NLM_F_DUMP = 0x0300
_NLMSG_ERROR = 2
_NLMSG_DONE = 3
_UDIAG_SHOW_PEER = 0x04
_UNIX_DIAG_PEER = 2


def _recv_with_fds(sock: socket.socket) -> Tuple[bytes, List[int]]:
    data, ancdata, _flags, _addr = sock.recvmsg(_MAX_MSG_BYTES, _CMSG_SPACE)
    fds: List[int] = []
    for cmsg_level, cmsg_type, cmsg_data in ancdata:
        if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
            arr = array.array("i")
            usable = len(cmsg_data) - (len(cmsg_data) % arr.itemsize)
            arr.frombytes(cmsg_data[:usable])
            fds.extend(arr)
    return data, fds


def _send_with_fds(sock: socket.socket, data: bytes, fds: List[int]) -> None:
    if not data and not fds:
        return
    ancdata = []
    if fds:
        ancdata.append((socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds)))
    sent = sock.sendmsg([data], ancdata)
    remaining = data[sent:]
    while remaining:
        n = sock.send(remaining)
        remaining = remaining[n:]


def _send_nonblock_with_fds(sock: socket.socket, data: bytes, fds: List[int]) -> Tuple[int, bool]:
    """Attempt a single non-blocking sendmsg; returns (bytes_sent, fds_sent)."""
    if not data and not fds:
        return 0, False
    ancdata = []
    if fds:
        ancdata.append((socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds)))
    try:
        sent = sock.sendmsg([data], ancdata)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return 0, False
        raise
    return sent, bool(fds and sent > 0)


def _close_fds(fds: Sequence[int]) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def query_unix_socket_peer_map() -> Dict[int, int]:
    """Query Linux NETLINK_SOCK_DIAG to map every AF_UNIX socket inode -> peer inode."""
    peers: Dict[int, int] = {}
    try:
        nl = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, _NETLINK_SOCK_DIAG)
    except OSError:
        return peers

    try:
        nl.settimeout(1.0)
        # struct unix_diag_req: u8 family, u8 proto, u16 pad, u32 states, u32 ino, u32 show, u32 cookie[2]
        req = struct.pack("=BBHIIIII", socket.AF_UNIX, 0, 0, 0xFFFFFFFF, 0, _UDIAG_SHOW_PEER, 0, 0)
        nlh = struct.pack("=IHHII", 16 + len(req), _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST | _NLM_F_DUMP, 1, 0)
        nl.send(nlh + req)

        done = False
        while not done:
            data = nl.recv(65536)
            if not data:
                break
            off = 0
            while off + 16 <= len(data):
                nlmsg_len, nlmsg_type, _flags, _seq, _pid = struct.unpack_from("=IHHII", data, off)
                if nlmsg_len < 16 or off + nlmsg_len > len(data):
                    done = True
                    break
                if nlmsg_type == _NLMSG_DONE or nlmsg_type == _NLMSG_ERROR:
                    done = True
                    break
                if nlmsg_type == _SOCK_DIAG_BY_FAMILY and nlmsg_len >= 32:
                    _fam, _stype, _state, _pad, ino, _c0, _c1 = struct.unpack_from("=BBBBIII", data, off + 16)
                    attr_off = off + 32
                    msg_end = off + nlmsg_len
                    while attr_off + 4 <= msg_end:
                        rta_len, rta_type = struct.unpack_from("=HH", data, attr_off)
                        if rta_len < 4:
                            break
                        if rta_type == _UNIX_DIAG_PEER and rta_len >= 8 and attr_off + 8 <= msg_end:
                            peer_ino = struct.unpack_from("=I", data, attr_off + 4)[0]
                            if peer_ino:
                                peers[ino] = peer_ino
                        attr_off += (rta_len + 3) & ~3
                off += (nlmsg_len + 3) & ~3
    except OSError:
        pass
    finally:
        nl.close()

    return peers


@dataclass
class _ProxyChannel:
    channel_id: int
    client_sock: Optional[socket.socket]
    upstream_sock: Optional[socket.socket]
    client_peer_inode: Optional[int] = None
    buffered_from_upstream: Deque[Tuple[bytes, List[int]]] = field(default_factory=deque)
    buffered_from_client: Deque[Tuple[bytes, List[int]]] = field(default_factory=deque)
    bytes_c2u: int = 0
    bytes_u2c: int = 0


class WaylandSocketProxy:
    """Multi-connection stateful AF_UNIX SOCK_STREAM proxy supporting exact CRIU re-attach."""

    def __init__(self, upstream_path: Path, listen_path: Path, name: str = "UnixStreamProxy") -> None:
        self.upstream_path = Path(upstream_path)
        self.listen_path = Path(listen_path)
        self.name = name

        self._lock = threading.Lock()
        self._wakeup_r, self._wakeup_w = os.pipe()
        os.set_blocking(self._wakeup_r, False)
        os.set_blocking(self._wakeup_w, False)

        self._listen_sock: Optional[socket.socket] = None
        self._channels: Dict[int, _ProxyChannel] = {}
        self._next_channel_id = 1

        self._paused = False
        self._reattach_queue: Deque[int] = deque()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._connected_event = threading.Event()

    def _wake(self) -> None:
        try:
            os.write(self._wakeup_w, b"\x01")
        except OSError:
            pass

    def start(self, mode: int = 0o666) -> None:
        if self._running:
            return
        if self.listen_path.exists():
            self.listen_path.unlink()
        self.listen_path.parent.mkdir(parents=True, exist_ok=True)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.listen_path))
        os.chmod(self.listen_path, mode)
        srv.listen(32)
        srv.setblocking(False)
        self._listen_sock = srv

        self._running = True
        self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
        self._thread.start()

    def wait_connected(self, timeout: float = 5.0) -> bool:
        return self._connected_event.wait(timeout=timeout)

    def refresh_peer_inodes(self, peer_map: Optional[Dict[int, int]] = None) -> Dict[int, int]:
        """Refresh client_peer_inode on all active channels. Returns {channel_id: client_peer_inode}."""
        if peer_map is None:
            peer_map = query_unix_socket_peer_map()
        resolved: Dict[int, int] = {}
        with self._lock:
            for cid, ch in self._channels.items():
                if ch.client_sock is not None:
                    try:
                        local_ino = os.fstat(ch.client_sock.fileno()).st_ino
                        peer_ino = peer_map.get(local_ino)
                        if peer_ino:
                            ch.client_peer_inode = peer_ino
                    except OSError:
                        pass
                if ch.upstream_sock is not None and ch.client_peer_inode is not None:
                    resolved[cid] = ch.client_peer_inode
        return resolved

    def get_active_client_peer_inodes(self, peer_map: Optional[Dict[int, int]] = None) -> List[int]:
        """Return exact client-side socket inodes for all live proxied channels."""
        resolved = self.refresh_peer_inodes(peer_map=peer_map)
        return [resolved[cid] for cid in sorted(resolved)]

    def active_channel_count(self) -> int:
        with self._lock:
            return sum(1 for ch in self._channels.values() if ch.upstream_sock is not None)

    def pause_for_checkpoint(self, peer_map: Optional[Dict[int, int]] = None) -> None:
        """Record peer inodes, buffer upstream events, and keep upstream sockets alive across CRIU dump."""
        self.refresh_peer_inodes(peer_map=peer_map)
        with self._lock:
            self._paused = True
        self._wake()

    def arm_restore_reconnect(self) -> None:
        """Queue all live upstream channels to re-attach on incoming `criu restore` connect() calls."""
        with self._lock:
            self._reattach_queue.clear()
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.upstream_sock is not None:
                    self._reattach_queue.append(cid)
            self._paused = True
        self._wake()

    def _drain_client_to_upstream_locked(self, ch: _ProxyChannel) -> None:
        """Drain any unread client->upstream bytes/fds before replacing `ch.client_sock`.

        Prevents losing in-flight X11/Wayland/D-Bus requests written by non-Vulkan
        game threads (e.g., Wine's X11 event loop) between `pause_for_checkpoint()`
        and `criu dump`, which would otherwise desynchronize X11 sequence numbers and
        cause `xcb_wait_for_reply()` inside `vkCreateSwapchainKHR` to hang forever.
        """
        cli = ch.client_sock
        if cli is None or ch.upstream_sock is None:
            return
        while True:
            try:
                data, fds = _recv_with_fds(cli)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                break
            if not data and not fds:
                break
            ch.buffered_from_client.append((data, fds))
        self._flush_c2u_locked(ch)

    def prepare_restore_client_socket(self) -> socket.socket:
        """Bind a fresh inheritable socketpair to the primary live upstream channel."""
        proxy_end, client_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        proxy_end.setblocking(False)
        os.set_inheritable(client_end.fileno(), True)

        with self._lock:
            target_ch: Optional[_ProxyChannel] = None
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.upstream_sock is not None:
                    target_ch = ch
                    break
            if target_ch is None:
                proxy_end.close()
                client_end.close()
                raise RuntimeError(f"No live upstream channel available on {self.name} to re-attach")

            if target_ch.client_sock is not None:
                self._drain_client_to_upstream_locked(target_ch)
                try:
                    target_ch.client_sock.close()
                except OSError:
                    pass
            target_ch.client_sock = proxy_end
            self._paused = True
        self._wake()
        return client_end

    def prepare_restore_inherit_fds(
        self,
        allowed_inodes: Optional[set[int]] = None,
        nonblock_inodes: Optional[set[int]] = None,
    ) -> Dict[int, socket.socket]:
        """Exact 1-to-1 socketpair map `{dumped_client_peer_inode: inheritable_client_socket}`.

        Caller passes each socket's fd to CRIU as `--inherit-fd fd[<fd>]:socket:[<peer_ino>]`
        (or transfers them over SCM_RIGHTS to a privileged CRIU helper).
        Preserves `O_NONBLOCK` on `client_end` for sockets listed in `nonblock_inodes`
        (crucial for libxcb/SDL2/Wayland/PipeWire/D-Bus, since CRIU does not re-apply
        `O_NONBLOCK` onto inherited fds).
        After creating each socketpair, updates each channel's `client_peer_inode`
        to the newly created `client_end`'s inode so back-to-back suspend/resume
        cycles keep accurate inode mappings.
        """
        result: Dict[int, socket.socket] = {}
        with self._lock:
            self._reattach_queue.clear()
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.upstream_sock is None or ch.client_peer_inode is None:
                    continue
                old_peer_ino = ch.client_peer_inode
                if allowed_inodes is not None and old_peer_ino not in allowed_inodes:
                    continue
                proxy_end, client_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                proxy_end.setblocking(False)
                if nonblock_inodes is not None and old_peer_ino in nonblock_inodes:
                    client_end.setblocking(False)
                os.set_inheritable(client_end.fileno(), True)
                if ch.client_sock is not None:
                    self._drain_client_to_upstream_locked(ch)
                    try:
                        ch.client_sock.close()
                    except OSError:
                        pass
                ch.client_sock = proxy_end
                try:
                    ch.client_peer_inode = os.fstat(client_end.fileno()).st_ino
                except OSError:
                    pass
                result[old_peer_ino] = client_end
            self._paused = True
        self._wake()
        return result

    def resume_after_restore(self) -> None:
        """Flush buffered upstream events and resume normal forwarding."""
        with self._lock:
            self._reattach_queue.clear()
            self._paused = False
        self._wake()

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
                while ch.buffered_from_upstream:
                    _, fds = ch.buffered_from_upstream.popleft()
                    _close_fds(fds)
                while ch.buffered_from_client:
                    _, fds = ch.buffered_from_client.popleft()
                    _close_fds(fds)
            self._channels.clear()

        for fd in (self._wakeup_r, self._wakeup_w):
            try:
                os.close(fd)
            except OSError:
                pass
        if self.listen_path.exists():
            try:
                self.listen_path.unlink()
            except OSError:
                pass

    def _flush_u2c_locked(self, ch: _ProxyChannel) -> None:
        """Non-blocking flush of upstream->client queue. Never blocks the proxy event loop."""
        if self._paused or ch.client_sock is None:
            return
        while ch.buffered_from_upstream:
            data, fds = ch.buffered_from_upstream[0]
            try:
                sent, fds_sent = _send_nonblock_with_fds(ch.client_sock, data, fds)
            except OSError:
                break
            if sent == 0 and not fds_sent:
                # Client socket send buffer full (e.g., paused during FREEZE); wait for EVENT_WRITE
                break
            ch.bytes_u2c += sent
            if fds_sent:
                _close_fds(fds)
                fds = []
            if sent < len(data):
                ch.buffered_from_upstream[0] = (data[sent:], fds)
                break
            ch.buffered_from_upstream.popleft()
            if fds:
                _close_fds(fds)

    def _flush_c2u_locked(self, ch: _ProxyChannel) -> None:
        """Non-blocking flush of client->upstream queue. Never blocks the proxy event loop."""
        if ch.upstream_sock is None:
            return
        while ch.buffered_from_client:
            data, fds = ch.buffered_from_client[0]
            try:
                sent, fds_sent = _send_nonblock_with_fds(ch.upstream_sock, data, fds)
            except OSError:
                break
            if sent == 0 and not fds_sent:
                break
            ch.bytes_c2u += sent
            if fds_sent:
                _close_fds(fds)
                fds = []
            if sent < len(data):
                ch.buffered_from_client[0] = (data[sent:], fds)
                break
            ch.buffered_from_client.popleft()
            if fds:
                _close_fds(fds)

    def _loop(self) -> None:
        while self._running:
            sel = selectors.DefaultSelector()
            try:
                sel.register(self._wakeup_r, selectors.EVENT_READ, ("wake", 0))
            except (OSError, ValueError):
                sel.close()
                break

            with self._lock:
                listen_sock = self._listen_sock
                paused = self._paused
                channel_snapshot: List[Tuple[int, Optional[socket.socket], Optional[socket.socket], bool, bool]] = []
                for cid, ch in list(self._channels.items()):
                    self._flush_u2c_locked(ch)
                    self._flush_c2u_locked(ch)
                    channel_snapshot.append(
                        (
                            cid,
                            ch.client_sock,
                            ch.upstream_sock,
                            bool(ch.buffered_from_upstream),
                            bool(ch.buffered_from_client),
                        )
                    )

            if listen_sock is not None:
                try:
                    sel.register(listen_sock, selectors.EVENT_READ, ("accept", 0))
                except (OSError, ValueError):
                    pass
            for cid, cli, up, need_cli_w, need_up_w in channel_snapshot:
                if cli is not None:
                    # Keep reading client->upstream even while paused so in-flight requests
                    # sent by non-Vulkan threads (e.g. Wine X11 thread) before `criu dump`
                    # are never dropped (preserving X11/Wayland/D-Bus sequence numbers);
                    # only upstream->client writes are paused and buffered in memory.
                    ev = selectors.EVENT_READ | (selectors.EVENT_WRITE if (need_cli_w and not paused) else 0)
                    try:
                        sel.register(cli, ev, ("client", cid))
                    except (OSError, ValueError):
                        pass
                if up is not None:
                    ev = selectors.EVENT_READ | (selectors.EVENT_WRITE if need_up_w else 0)
                    try:
                        sel.register(up, ev, ("upstream", cid))
                    except (OSError, ValueError):
                        pass

            try:
                events = sel.select(timeout=0.5)
            except OSError:
                sel.close()
                continue
            sel.close()

            for key, mask in events:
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
                    if mask & selectors.EVENT_WRITE:
                        with self._lock:
                            ch = self._channels.get(cid)
                            if ch is not None:
                                self._flush_u2c_locked(ch)
                    if mask & selectors.EVENT_READ:
                        self._handle_client_readable(cid)
                elif tag == "upstream":
                    if mask & selectors.EVENT_WRITE:
                        with self._lock:
                            ch = self._channels.get(cid)
                            if ch is not None:
                                self._flush_c2u_locked(ch)
                    if mask & selectors.EVENT_READ:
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
            cli.setblocking(False)

            peer_ino: Optional[int] = None
            try:
                local_ino = os.fstat(cli.fileno()).st_ino
                peer_ino = query_unix_socket_peer_map().get(local_ino)
            except OSError:
                pass

            with self._lock:
                reattached = False
                while self._reattach_queue:
                    target_cid = self._reattach_queue.popleft()
                    target_ch = self._channels.get(target_cid)
                    if target_ch is not None and target_ch.upstream_sock is not None:
                        if target_ch.client_sock is not None:
                            try:
                                target_ch.client_sock.close()
                            except OSError:
                                pass
                        target_ch.client_sock = cli
                        if peer_ino is not None:
                            target_ch.client_peer_inode = peer_ino
                        self._connected_event.set()
                        reattached = True
                        break
                if reattached:
                    continue

            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                up.connect(str(self.upstream_path))
            except OSError:
                cli.close()
                up.close()
                continue
            up.setblocking(False)

            with self._lock:
                cid = self._next_channel_id
                self._next_channel_id += 1
                self._channels[cid] = _ProxyChannel(
                    channel_id=cid,
                    client_sock=cli,
                    upstream_sock=up,
                    client_peer_inode=peer_ino,
                )
            self._connected_event.set()

    def _handle_client_readable(self, cid: int) -> None:
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                return
            cli = ch.client_sock
            up = ch.upstream_sock
            paused = self._paused
        if cli is None or up is None:
            return

        try:
            data, fds = _recv_with_fds(cli)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            data, fds = b"", []

        if not data and not fds:
            with self._lock:
                ch = self._channels.get(cid)
                if ch is not None and ch.client_sock is cli:
                    try:
                        cli.close()
                    except OSError:
                        pass
                    ch.client_sock = None
                    # If NOT paused for checkpoint, this was a normal client close (e.g., RADV WSI
                    # closing its temporary connection during FREEZE) -> close upstream too!
                    if not self._paused and not paused:
                        if ch.upstream_sock is not None:
                            try:
                                ch.upstream_sock.close()
                            except OSError:
                                pass
                            ch.upstream_sock = None
                        while ch.buffered_from_upstream:
                            _, bfds = ch.buffered_from_upstream.popleft()
                            _close_fds(bfds)
                        while ch.buffered_from_client:
                            _, bfds = ch.buffered_from_client.popleft()
                            _close_fds(bfds)
                        self._channels.pop(cid, None)
            return

        with self._lock:
            ch = self._channels.get(cid)
            if ch is None or ch.upstream_sock is None:
                _close_fds(fds)
                return
            ch.buffered_from_client.append((data, fds))
            self._flush_c2u_locked(ch)

    def _handle_upstream_readable(self, cid: int) -> None:
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                return
            cli = ch.client_sock
            up = ch.upstream_sock
            paused = self._paused
        if up is None:
            return

        try:
            data, fds = _recv_with_fds(up)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            data, fds = b"", []

        if not data and not fds:
            with self._lock:
                ch = self._channels.get(cid)
                if ch is not None and ch.upstream_sock is up:
                    try:
                        up.close()
                    except OSError:
                        pass
                    ch.upstream_sock = None
                    if ch.client_sock is not None:
                        try:
                            ch.client_sock.close()
                        except OSError:
                            pass
                        ch.client_sock = None
                    self._channels.pop(cid, None)
            return

        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                _close_fds(fds)
                return
            ch.buffered_from_upstream.append((data, fds))
            if not self._paused and not paused:
                self._flush_u2c_locked(ch)


def _safe_iterdir(path: Path) -> List[Path]:
    try:
        return list(path.iterdir())
    except OSError:
        return []


def find_connected_unix_stream_inodes(pid: int) -> List[int]:
    """Return socket inodes of connected AF_UNIX SOCK_STREAM fds owned by `pid`."""
    fd_dir = Path(f"/proc/{pid}/fd")
    pid_sock_inodes: set[int] = set()
    if not fd_dir.exists():
        return []
    for entry in _safe_iterdir(fd_dir):
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            try:
                pid_sock_inodes.add(int(target[8:-1]))
            except ValueError:
                continue

    if not pid_sock_inodes:
        return []

    connected: List[int] = []
    try:
        lines = Path("/proc/net/unix").read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return []

    for line in lines:
        parts = line.split()
        if len(parts) < 7:
            continue
        sock_type = parts[4]  # 0001 = SOCK_STREAM
        state = parts[5]      # 03 = SS_CONNECTED
        try:
            inode = int(parts[6])
        except ValueError:
            continue
        if sock_type == "0001" and state == "03" and inode in pid_sock_inodes:
            connected.append(inode)
    return connected


def find_tree_nonblock_socket_inodes(root_pid: int) -> set[int]:
    """Return socket inodes across `root_pid` and descendants that have O_NONBLOCK set."""
    nonblock: set[int] = set()
    for pid in _collect_process_tree_pids(root_pid):
        fd_dir = Path(f"/proc/{pid}/fd")
        fdinfo_dir = Path(f"/proc/{pid}/fdinfo")
        if not fd_dir.is_dir():
            continue
        for entry in _safe_iterdir(fd_dir):
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if not (target.startswith("socket:[") and target.endswith("]")):
                continue
            try:
                ino = int(target[8:-1])
                info = (fdinfo_dir / entry.name).read_text(encoding="utf-8", errors="ignore")
            except (OSError, ValueError):
                continue
            for line in info.splitlines():
                if line.startswith("flags:"):
                    try:
                        flags = int(line.split()[1], 8)
                        if flags & os.O_NONBLOCK:
                            nonblock.add(ino)
                    except (ValueError, IndexError):
                        pass
                    break
    return nonblock


def find_tree_connected_unix_stream_inodes(root_pid: int) -> List[int]:
    """Return truly EXTERNAL connected AF_UNIX SOCK_STREAM socket inodes across `root_pid` and descendants.

    Sockets whose peer also belongs to the same process tree (e.g., Wine `wineserver`
    IPC sockets or internal socketpairs) are excluded so CRIU dumps them natively.
    """
    pids = _collect_process_tree_pids(root_pid)
    tree_all_sock_inodes: set[int] = set()
    connected_ordered: List[int] = []
    seen: set[int] = set()
    for pid in pids:
        fd_dir = Path(f"/proc/{pid}/fd")
        if fd_dir.exists():
            for entry in _safe_iterdir(fd_dir):
                try:
                    target = os.readlink(entry)
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    try:
                        tree_all_sock_inodes.add(int(target[8:-1]))
                    except ValueError:
                        pass
        for ino in find_connected_unix_stream_inodes(pid):
            if ino not in seen:
                seen.add(ino)
                connected_ordered.append(ino)

    peer_map = query_unix_socket_peer_map()
    external: List[int] = []
    for ino in connected_ordered:
        peer = peer_map.get(ino)
        if peer is not None and peer in tree_all_sock_inodes:
            continue
        external.append(ino)
    return external


_CRIU_NATIVE_CHAR_PREFIXES = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
    "/dev/tty",
    "/dev/pts/",
    "/dev/ptmx",
    "/dev/console",
)


def find_tree_external_char_devices(root_pid: int) -> List[Dict[str, object]]:
    """Find open character devices (e.g., `/dev/hidraw*`, `/dev/input/*`) in `root_pid` tree.

    CRIU cannot natively dump arbitrary hardware char devices like Wine's `winebus.sys`
    `/dev/hidraw*` handles, but supports `--external file[mnt_id:ino]` on dump and
    re-opening + `--inherit-fd fd[N]:file[mnt_id:ino]` on restore so controllers keep working!
    """
    import stat as _stat

    pids = _collect_process_tree_pids(root_pid)
    seen: set[tuple[int, int]] = set()
    devices: List[Dict[str, object]] = []
    for pid in pids:
        fd_dir = Path(f"/proc/{pid}/fd")
        fdinfo_dir = Path(f"/proc/{pid}/fdinfo")
        if not fd_dir.is_dir():
            continue
        for entry in _safe_iterdir(fd_dir):
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if not target.startswith("/dev/"):
                continue
            if any(target == p or target.startswith(p) for p in _CRIU_NATIVE_CHAR_PREFIXES):
                continue
            try:
                st = os.stat(entry)
            except OSError:
                continue
            if not _stat.S_ISCHR(st.st_mode):
                continue
            mnt_id = -1
            flags = 0
            try:
                for line in (fdinfo_dir / entry.name).read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("mnt_id:"):
                        mnt_id = int(line.split(":", 1)[1].strip())
                    elif line.startswith("flags:"):
                        flags = int(line.split(":", 1)[1].strip(), 8)
            except (OSError, ValueError):
                continue
            if mnt_id < 0:
                continue
            key = (mnt_id, st.st_ino)
            if key in seen:
                continue
            seen.add(key)
            devices.append(
                {
                    "mnt_id": mnt_id,
                    "ino": st.st_ino,
                    "path": target,
                    "flags": flags,
                }
            )
    return devices


def _collect_process_tree_pids(root_pid: int) -> List[int]:
    children: Dict[int, List[int]] = {}
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            ppid = int(stat_text[rparen + 2 :].split()[1])
            children.setdefault(ppid, []).append(pid)
        except (OSError, ValueError, IndexError):
            continue
    out: List[int] = []
    queue: Deque[int] = deque([root_pid])
    while queue:
        cur = queue.popleft()
        if cur not in out:
            out.append(cur)
            queue.extend(children.get(cur, ()))
    return out


# Generalized alias for proxying Wayland, X11/XWayland, PipeWire, PulseAudio, and D-Bus streams
UnixStreamProxy = WaylandSocketProxy


def _pop_complete_dbus_msg(buf: bytearray) -> Optional[Tuple[int, bytes]]:
    """Pop one complete binary D-Bus message `(msg_type, raw_bytes)` from `buf`, or `None`.

    Header layout (16 bytes):
      byte 0: endianness (`'l'` = 0x6c little-endian, `'B'` = 0x42 big-endian)
      byte 1: msg_type (1=METHOD_CALL, 2=METHOD_RETURN, 3=ERROR, 4=SIGNAL)
      byte 2: flags
      byte 3: protocol version (1)
      bytes 4..7:  body_len (u32)
      bytes 8..11: serial (u32)
      bytes 12..15: header_fields_len (u32), padded to 8-byte boundary
    """
    if len(buf) < 16:
        return None
    endian = buf[0]
    if endian not in (0x6C, 0x42) or buf[3] != 1:
        return None
    bo = "<" if endian == 0x6C else ">"
    msg_type = buf[1]
    body_len, _serial, fields_len = struct.unpack_from(f"{bo}III", buf, 4)
    padded_fields = (fields_len + 7) & ~7
    total = 16 + padded_fields + body_len
    if total > 128 * 1024 * 1024:
        return None
    if len(buf) < total:
        return None
    raw = bytes(buf[:total])
    del buf[:total]
    return (msg_type, raw)


@dataclass
class _DbusChannelState:
    c2u_begun: bool = False
    c2u_tail: bytes = b""
    u2c_binary: bool = False
    u2c_buf: bytearray = field(default_factory=bytearray)
    u2c_paused_filtering: bool = False
    u2c_already_sent: int = 0
    dropped_signals: int = 0
    dropped_bytes: int = 0


class DbusStreamProxy(WaylandSocketProxy):
    """D-Bus Unix stream proxy that drops unsolicited broadcast SIGNALs while paused on disk.

    During multi-hour same-boot sleeps, `dbus-daemon` broadcasts megabytes of system/session
    signals (UPower, BlueZ, systemd, PipeWire). Dropping `SIGNAL` (`msg_type == 4`) frames
    while `_paused == True` keeps memory flat while preserving 100% of `METHOD_RETURN`,
    `ERROR`, `METHOD_CALL`, and exact D-Bus message boundaries.
    """

    def __init__(self, upstream_path: Path, listen_path: Path, name: str = "DBusProxy") -> None:
        super().__init__(upstream_path=upstream_path, listen_path=listen_path, name=name)
        self._dbus_ch: Dict[int, _DbusChannelState] = {}

    def _ensure_dbus_locked(self, cid: int) -> _DbusChannelState:
        st = self._dbus_ch.get(cid)
        if st is None:
            st = _DbusChannelState()
            self._dbus_ch[cid] = st
        return st

    def pause_for_checkpoint(self, peer_map: Optional[Dict[int, int]] = None) -> None:
        super().pause_for_checkpoint(peer_map=peer_map)
        with self._lock:
            for cid, ch in self._channels.items():
                if ch.upstream_sock is None:
                    continue
                st = self._ensure_dbus_locked(cid)
                if not st.u2c_paused_filtering:
                    st.u2c_paused_filtering = True
                    st.u2c_already_sent = len(st.u2c_buf)
                st.dropped_signals = 0
                st.dropped_bytes = 0

    def resume_after_restore(self) -> None:
        with self._lock:
            for cid, st in self._dbus_ch.items():
                ch = self._channels.get(cid)
                if st.u2c_paused_filtering and ch is not None and len(st.u2c_buf) > st.u2c_already_sent:
                    ch.buffered_from_upstream.append((bytes(st.u2c_buf[st.u2c_already_sent:]), []))
                st.u2c_paused_filtering = False
                st.u2c_already_sent = 0
        super().resume_after_restore()

    def _observe_c2u_begin_locked(self, st: _DbusChannelState, data: bytes) -> None:
        if st.c2u_begun or not data:
            return
        window = st.c2u_tail + data
        if b"BEGIN\r\n" in window:
            st.c2u_begun = True
            st.c2u_tail = b""
        else:
            st.c2u_tail = window[-16:]

    def _observe_u2c_dbus_locked(self, st: _DbusChannelState, data: bytes, paused_filter: bool) -> bytes:
        if not data:
            return b""
        if not st.u2c_binary:
            if not st.c2u_begun:
                return data
            # Client already sent BEGIN\r\n; any remaining server SASL lines end in \r\n,
            # and the first binary D-Bus message starts with 'l' (0x6c) or 'B' (0x42).
            if data[0] in (0x6C, 0x42) and (len(data) < 4 or data[3] == 1):
                st.u2c_binary = True
            else:
                return data

        st.u2c_buf.extend(data)
        if not paused_filter:
            while True:
                if _pop_complete_dbus_msg(st.u2c_buf) is None:
                    # Guard against non-binary desync
                    if len(st.u2c_buf) >= 16 and (st.u2c_buf[0] not in (0x6C, 0x42) or st.u2c_buf[3] != 1):
                        st.u2c_binary = False
                        st.u2c_buf.clear()
                    break
            return data

        out_parts: List[bytes] = []
        while True:
            item = _pop_complete_dbus_msg(st.u2c_buf)
            if item is None:
                if len(st.u2c_buf) >= 16 and (st.u2c_buf[0] not in (0x6C, 0x42) or st.u2c_buf[3] != 1):
                    # Unexpected framing; fail open cleanly
                    rem = bytes(st.u2c_buf[st.u2c_already_sent:])
                    st.u2c_buf.clear()
                    st.u2c_already_sent = 0
                    st.u2c_binary = False
                    if rem:
                        out_parts.append(rem)
                break
            msg_type, raw_msg = item
            if st.u2c_already_sent > 0:
                skip = min(st.u2c_already_sent, len(raw_msg))
                st.u2c_already_sent -= skip
                if skip < len(raw_msg):
                    out_parts.append(raw_msg[skip:])
                continue
            if msg_type == 4:  # DBUS_MESSAGE_TYPE_SIGNAL
                st.dropped_signals += 1
                st.dropped_bytes += len(raw_msg)
                continue
            out_parts.append(raw_msg)
        return b"".join(out_parts)

    def _handle_client_readable(self, cid: int) -> None:
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                return
            cli = ch.client_sock
            up = ch.upstream_sock
            paused = self._paused
        if cli is None or up is None:
            return
        try:
            data, fds = _recv_with_fds(cli)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            data, fds = b"", []
        if not data and not fds:
            with self._lock:
                ch = self._channels.get(cid)
                if ch is not None and ch.client_sock is cli:
                    try:
                        cli.close()
                    except OSError:
                        pass
                    ch.client_sock = None
                    if not self._paused and not paused:
                        if ch.upstream_sock is not None:
                            try:
                                ch.upstream_sock.close()
                            except OSError:
                                pass
                            ch.upstream_sock = None
                        while ch.buffered_from_upstream:
                            _, bfds = ch.buffered_from_upstream.popleft()
                            _close_fds(bfds)
                        while ch.buffered_from_client:
                            _, bfds = ch.buffered_from_client.popleft()
                            _close_fds(bfds)
                        self._channels.pop(cid, None)
                        self._dbus_ch.pop(cid, None)
            return
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None or ch.upstream_sock is None:
                _close_fds(fds)
                return
            st = self._ensure_dbus_locked(cid)
            self._observe_c2u_begin_locked(st, data)
            ch.buffered_from_client.append((data, fds))
            self._flush_c2u_locked(ch)

    def _handle_upstream_readable(self, cid: int) -> None:
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                return
            up = ch.upstream_sock
            paused = self._paused
        if up is None:
            return
        try:
            data, fds = _recv_with_fds(up)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            data, fds = b"", []
        if not data and not fds:
            with self._lock:
                ch = self._channels.get(cid)
                if ch is not None and ch.upstream_sock is up:
                    try:
                        up.close()
                    except OSError:
                        pass
                    ch.upstream_sock = None
                    if ch.client_sock is not None:
                        try:
                            ch.client_sock.close()
                        except OSError:
                            pass
                        ch.client_sock = None
                    self._channels.pop(cid, None)
                    self._dbus_ch.pop(cid, None)
            return
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                _close_fds(fds)
                return
            st = self._ensure_dbus_locked(cid)
            is_paused_now = self._paused or paused
            if is_paused_now and not fds:
                if not st.u2c_paused_filtering:
                    st.u2c_paused_filtering = True
                    st.u2c_already_sent = len(st.u2c_buf)
                out_data = self._observe_u2c_dbus_locked(st, data, paused_filter=True)
                if out_data:
                    ch.buffered_from_upstream.append((out_data, []))
            else:
                out_data = self._observe_u2c_dbus_locked(st, data, paused_filter=False)
                if out_data or fds:
                    ch.buffered_from_upstream.append((out_data, fds))
                    if not is_paused_now:
                        self._flush_u2c_locked(ch)


def create_x11_proxy(
    upstream_display: str = ":0",
    proxy_display_num: int = 99,
) -> tuple[UnixStreamProxy, str]:
    """Create a stateful X11/XWayland protocol-aware proxy socket at /tmp/.X11-unix/X<proxy_display_num>."""
    from .x11_protocol import X11ProtocolProxy

    upstream_num = upstream_display.lstrip(":").split(".", 1)[0]
    upstream_path = Path(f"/tmp/.X11-unix/X{upstream_num}")
    listen_path = Path(f"/tmp/.X11-unix/X{proxy_display_num}")
    return (
        X11ProtocolProxy(
            upstream_path=upstream_path,
            listen_path=listen_path,
            name=f"X11Proxy(:{proxy_display_num})",
        ),
        f":{proxy_display_num}",
    )


def create_pipewire_proxy(
    uid: int,
    proxy_path: Path,
    remote_name: str = "pipewire-0",
) -> UnixStreamProxy:
    """Create a stateful PipeWire socket proxy for audio stream continuity across CRIU."""
    upstream_path = Path(f"/run/user/{uid}") / remote_name
    return UnixStreamProxy(upstream_path=upstream_path, listen_path=proxy_path, name="PipeWireProxy")


def _discover_xauthority(uid: int, explicit_path: Optional[str] = None) -> Optional[Path]:
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p
    run_dir = Path(f"/run/user/{uid}")
    if run_dir.is_dir():
        candidates = sorted(run_dir.glob("xauth_*"), key=lambda x: x.stat().st_mtime, reverse=True)
        if candidates:
            return candidates[0]
    home_xauth = Path(os.path.expanduser("~/.Xauthority"))
    if home_xauth.is_file():
        return home_xauth
    return None


def build_mirrored_xauthority(
    source_xauth: Path,
    dest_xauth: Path,
    source_display_num: str,
    proxy_display_num: int,
) -> Path:
    """Copy Xauthority entries and mirror `source_display_num` cookies onto `proxy_display_num`."""
    raw = source_xauth.read_bytes()
    out = bytearray(raw)
    src_num_bytes = source_display_num.encode("ascii")
    dst_num_bytes = str(proxy_display_num).encode("ascii")

    off = 0
    n = len(raw)
    while off + 2 <= n:
        family = struct.unpack_from(">H", raw, off)[0]
        off += 2
        fields: List[bytes] = []
        valid = True
        for _ in range(4):
            if off + 2 > n:
                valid = False
                break
            flen = struct.unpack_from(">H", raw, off)[0]
            off += 2
            if off + flen > n:
                valid = False
                break
            fields.append(raw[off : off + flen])
            off += flen
        if not valid:
            break
        addr, num, name, data = fields
        if num == src_num_bytes:
            out.extend(struct.pack(">H", family))
            for item in (addr, dst_num_bytes, name, data):
                out.extend(struct.pack(">H", len(item)))
                out.extend(item)

    dest_xauth.parent.mkdir(parents=True, exist_ok=True)
    dest_xauth.write_bytes(bytes(out))
    os.chmod(dest_xauth, 0o600)
    return dest_xauth


def _pick_free_x11_display_num(start: int = 90, end: int = 199) -> int:
    for num in range(start, end + 1):
        sock_path = Path(f"/tmp/.X11-unix/X{num}")
        lock_path = Path(f"/tmp/.X{num}-lock")
        if lock_path.exists():
            continue
        if sock_path.exists():
            # Reclaim stale proxy sockets left behind by crashed sessions
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.15)
                probe.connect(str(sock_path))
                # Live socket — skip
                continue
            except OSError as exc:
                if exc.errno in (errno.ECONNREFUSED, errno.ENOENT):
                    try:
                        sock_path.unlink(missing_ok=True)
                    except OSError:
                        continue
                else:
                    continue
            finally:
                try:
                    probe.close()
                except OSError:
                    pass
        if not sock_path.exists() and not lock_path.exists():
            return num
    raise RuntimeError("No free X11 proxy display numbers available in range 90..199")


class GameProxyBundle:
    """Full per-game stateful proxy suite (Wayland + X11 + PipeWire + PulseAudio + D-Bus).

    Run this inside the game's user UID (e.g. `deck`) so `SO_PEERCRED` matches
    the user's session services (D-Bus, PipeWire, Wayland, Xwayland).

    For cross-process privileged `criu restore` (e.g. root helper invoked via
    `sudo -n` or Decky Loader), `serve_restore_fds_once()` transfers the exact
    `{dumped_client_inode: socketpair_fd}` pairs to the root CRIU helper over a
    private `AF_UNIX` `SCM_RIGHTS` handoff socket.
    """

    def __init__(
        self,
        session_dir: Path,
        uid: int,
        upstream_display: str = ":0",
        upstream_wayland: Optional[str] = None,
        xauthority: Optional[str] = None,
        upstream_gamescope_wayland: Optional[str] = None,
    ) -> None:
        self.session_dir = Path(session_dir)
        self.uid = uid
        self.upstream_display = upstream_display or ":0"
        self.upstream_wayland = upstream_wayland or os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        self.upstream_gamescope_wayland = (
            upstream_gamescope_wayland
            if upstream_gamescope_wayland is not None
            else os.environ.get("GAMESCOPE_WAYLAND_DISPLAY", "")
        ).strip()
        self.xauthority_src = _discover_xauthority(uid, xauthority or os.environ.get("XAUTHORITY"))

        self.proxies: Dict[str, UnixStreamProxy] = {}
        self.proxy_display: Optional[str] = None
        self.proxy_display_num: Optional[int] = None
        self.mirrored_xauth: Optional[Path] = None
        self.env_overrides: Dict[str, str] = {}
        self._held_idle_peers: List[socket.socket] = []
        self._started = False

    def start(self, preferred_x11_display_num: Optional[int] = None) -> Dict[str, str]:
        if self._started:
            return dict(self.env_overrides)

        self.session_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.session_dir, 0o755)
        env: Dict[str, str] = {}

        # 1. Wayland proxy (skip if upstream_wayland is identical to gamescope_wayland so
        #    Gaming Mode always exposes the dedicated `gamescope-0` socket at the exact path!)
        gs_wl = self.upstream_gamescope_wayland
        gs_up = (
            (Path(gs_wl) if gs_wl.startswith("/") else Path(f"/run/user/{self.uid}") / gs_wl)
            if gs_wl
            else None
        )
        wl_up = (
            Path(self.upstream_wayland)
            if self.upstream_wayland.startswith("/")
            else Path(f"/run/user/{self.uid}") / self.upstream_wayland
        )
        if wl_up.exists() and (gs_up is None or wl_up != gs_up):
            wl_listen = self.session_dir / "wayland-0"
            wl_proxy = UnixStreamProxy(wl_up, wl_listen, name="WaylandProxy")
            wl_proxy.start(mode=0o666)
            self.proxies["wayland"] = wl_proxy
            env["WAYLAND_DISPLAY"] = str(wl_listen)

        # 1b. Gamescope Wayland proxy (Gaming Mode direct surface channel)
        if gs_up is not None and gs_up.exists():
            gs_listen = self.session_dir / "gamescope-0"
            gs_proxy = UnixStreamProxy(gs_up, gs_listen, name="GamescopeWaylandProxy")
            gs_proxy.start(mode=0o666)
            self.proxies["gamescope_wayland"] = gs_proxy
            env["GAMESCOPE_WAYLAND_DISPLAY"] = str(gs_listen)

        # 2. X11 / XWayland proxy + mirrored Xauthority cookie
        up_num = self.upstream_display.lstrip(":").split(".", 1)[0]
        x11_up = Path(f"/tmp/.X11-unix/X{up_num}")
        if x11_up.exists():
            if preferred_x11_display_num is not None:
                pref_sock = Path(f"/tmp/.X11-unix/X{preferred_x11_display_num}")
                if pref_sock.exists():
                    # Reclaim stale preferred display socket if not actively listening
                    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try:
                        probe.settimeout(0.15)
                        probe.connect(str(pref_sock))
                        proxy_num = _pick_free_x11_display_num()
                    except OSError:
                        try:
                            pref_sock.unlink(missing_ok=True)
                        except OSError:
                            pass
                        proxy_num = (
                            preferred_x11_display_num
                            if not pref_sock.exists()
                            else _pick_free_x11_display_num()
                        )
                    finally:
                        try:
                            probe.close()
                        except OSError:
                            pass
                else:
                    proxy_num = preferred_x11_display_num
            else:
                proxy_num = _pick_free_x11_display_num()
            x11_proxy, display_val = create_x11_proxy(self.upstream_display, proxy_num)
            x11_proxy.start(mode=0o666)
            self.proxies["x11"] = x11_proxy
            self.proxy_display = display_val
            self.proxy_display_num = proxy_num
            env["DISPLAY"] = display_val
            if self.xauthority_src is not None:
                self.mirrored_xauth = build_mirrored_xauthority(
                    source_xauth=self.xauthority_src,
                    dest_xauth=self.session_dir / "xauthority",
                    source_display_num=up_num,
                    proxy_display_num=proxy_num,
                )
                env["XAUTHORITY"] = str(self.mirrored_xauth)

        # 3. PipeWire proxy
        pw_up = Path(f"/run/user/{self.uid}/pipewire-0")
        if pw_up.exists():
            pw_dir = self.session_dir / "pw"
            pw_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(pw_dir, 0o755)
            pw_proxy = UnixStreamProxy(pw_up, pw_dir / "pipewire-0", name="PipeWireProxy")
            pw_proxy.start(mode=0o666)
            self.proxies["pipewire"] = pw_proxy
            env["PIPEWIRE_RUNTIME_DIR"] = str(pw_dir)
            env["PIPEWIRE_REMOTE"] = "pipewire-0"

        # 4. Stateful PulseAudio proxy (replays streams across full reboots so winepulse/FMOD never hit EOF!)
        pa_up = Path(f"/run/user/{self.uid}/pulse/native")
        if pa_up.exists():
            from .pulse_protocol import PulseProtocolProxy

            pa_listen = self.session_dir / "pulse-native"
            pa_proxy = PulseProtocolProxy(pa_up, pa_listen, name="PulseProxy", uid=self.uid)
            pa_proxy.start(mode=0o666)
            self.proxies["pulse"] = pa_proxy
            env["PULSE_SERVER"] = f"unix:{pa_listen}"
            # Disable PulseAudio SHM/memfd rings so 100% of audio flows as pure inline socket PCM
            # frames (survives both same-boot CRIU and full post-reboot cold-boot recovery cleanly!).
            pa_conf = self.session_dir / "pulse-client.conf"
            try:
                pa_conf.write_text("enable-shm = no\nenable-memfd = no\n", encoding="utf-8")
                os.chmod(pa_conf, 0o644)
                env["PULSE_CLIENTCONFIG"] = str(pa_conf)
            except OSError:
                pass

        # 5. D-Bus Session Bus proxy (drops unsolicited SIGNAL floods while suspended)
        dbus_sess_up = Path(f"/run/user/{self.uid}/bus")
        if dbus_sess_up.exists():
            dbus_sess_listen = self.session_dir / "dbus-session.sock"
            dbus_sess_proxy = DbusStreamProxy(dbus_sess_up, dbus_sess_listen, name="DBusSessionProxy")
            dbus_sess_proxy.start(mode=0o666)
            self.proxies["dbus_session"] = dbus_sess_proxy
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={dbus_sess_listen}"

        # 6. D-Bus System Bus proxy (drops unsolicited SIGNAL floods while suspended)
        dbus_sys_up = Path("/run/dbus/system_bus_socket")
        if dbus_sys_up.exists():
            dbus_sys_listen = self.session_dir / "dbus-system.sock"
            dbus_sys_proxy = DbusStreamProxy(dbus_sys_up, dbus_sys_listen, name="DBusSystemProxy")
            dbus_sys_proxy.start(mode=0o666)
            self.proxies["dbus_system"] = dbus_sys_proxy
            env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={dbus_sys_listen}"

        self.env_overrides = env
        self._started = True
        return dict(env)

    def export_x11_state(self, allowed_inodes: Optional[set[int]] = None) -> Dict[str, object]:
        x11_prx = self.proxies.get("x11")
        if x11_prx is not None and hasattr(x11_prx, "export_state"):
            return x11_prx.export_state(allowed_inodes=allowed_inodes)
        return {}

    def set_x11_window_callback(self, callback: Optional[object]) -> None:
        x11_prx = self.proxies.get("x11")
        if x11_prx is not None and hasattr(x11_prx, "set_window_callback"):
            x11_prx.set_window_callback(callback)

    def cold_reconnect_x11(
        self,
        state: Dict[str, object],
        defer_map_windows: Optional[set[int]] = None,
        steam_game_id: int = 0,
    ) -> Dict[int, int]:
        x11_prx = self.proxies.get("x11")
        if x11_prx is None or not hasattr(x11_prx, "cold_reconnect_from_state"):
            return {}
        up_num = self.upstream_display.lstrip(":").split(".", 1)[0]
        return x11_prx.cold_reconnect_from_state(
            state=state,
            xauth_path=self.xauthority_src,
            upstream_display_num=up_num,
            defer_map_windows=defer_map_windows,
            steam_game_id=steam_game_id,
        )

    def export_pulse_state(self, allowed_inodes: Optional[set[int]] = None) -> Dict[str, object]:
        pa_prx = self.proxies.get("pulse")
        if pa_prx is not None and hasattr(pa_prx, "export_state"):
            return pa_prx.export_state(allowed_inodes=allowed_inodes)
        return {}

    def cold_reconnect_pulse(self, state: Dict[str, object]) -> Dict[str, int]:
        pa_prx = self.proxies.get("pulse")
        if pa_prx is None or not hasattr(pa_prx, "cold_reconnect_from_state"):
            return {"channels": 0, "streams": 0}
        return pa_prx.cold_reconnect_from_state(state=state)

    def pause_all(self) -> Dict[str, List[int]]:
        """Pause all proxies for checkpoint and return `{proxy_name: [client_peer_inodes]}`."""
        peer_map = query_unix_socket_peer_map()
        summary: Dict[str, List[int]] = {}
        for name, proxy in self.proxies.items():
            proxy.pause_for_checkpoint(peer_map=peer_map)
            summary[name] = proxy.get_active_client_peer_inodes(peer_map=peer_map)
        return summary

    def get_all_proxied_client_inodes(self) -> List[int]:
        peer_map = query_unix_socket_peer_map()
        seen: set[int] = set()
        out: List[int] = []
        for proxy in self.proxies.values():
            for ino in proxy.get_active_client_peer_inodes(peer_map=peer_map):
                if ino not in seen:
                    seen.add(ino)
                    out.append(ino)
        return out

    def get_held_idle_client_inodes(self, peer_map: Optional[Dict[int, int]] = None) -> List[int]:
        """Return client-side socket inodes paired with our held post-reboot keepalive peers.

        On the 2nd+ suspend after a cold-boot reboot, unproxied D-Bus sockets from the prior boot
        are connected to unnamed `socketpair` peers in `self._held_idle_peers`. Tracking their
        client inodes ensures we pass `--inherit-fd` for them on subsequent warm resumes (avoiding
        CRIU `SIGSEGV` in `unix_sk_connect` on unnamed peers) and persist them across another reboot.
        """
        if not self._held_idle_peers:
            return []
        pmap = peer_map if peer_map is not None else query_unix_socket_peer_map()
        # peer_map maps `{peer_ino: local_ino}` (and both directions for socketpairs); check both!
        rev_map: Dict[int, int] = {}
        for k, v in pmap.items():
            if v and k:
                rev_map.setdefault(v, k)
        out: List[int] = []
        seen: set[int] = set()
        for sock in list(self._held_idle_peers):
            try:
                fd = sock.fileno()
                if fd < 0:
                    continue
                local_ino = int(os.fstat(fd).st_ino)
            except OSError:
                continue
            client_ino = int(pmap.get(local_ino) or rev_map.get(local_ino) or 0)
            if client_ino > 0 and client_ino not in seen:
                seen.add(client_ino)
                out.append(client_ino)
        return out

    def arm_restore_all(self) -> None:
        for proxy in self.proxies.values():
            proxy.arm_restore_reconnect()

    def prepare_restore_inherit_fds(
        self,
        allowed_inodes: Optional[set[int]] = None,
        nonblock_inodes: Optional[set[int]] = None,
        keepalive_inodes: Optional[set[int]] = None,
    ) -> Tuple[Dict[int, socket.socket], List[str], List[int]]:
        """Prepare exact 1-to-1 socketpairs across all proxies for `criu restore --inherit-fd`.

        For any missing inode listed in `keepalive_inodes` (e.g., `dbus_session` / `dbus_system`
        connections across a full reboot or on subsequent warm cycles after a reboot), keep the
        peer end open instead of closing it so `libdbus-1`'s default `exit_on_disconnect=TRUE`
        does NOT immediately call `_exit(1)` the instant the restored game wakes up!

        Returns:
            (inode_to_socket, criu_extra_args, pass_fds)
        """
        inode_to_sock: Dict[int, socket.socket] = {}
        criu_args: List[str] = []
        pass_fds: List[int] = []

        # Close stale keepalive peers from any prior cycle before creating fresh ones for this restore
        if self._held_idle_peers:
            old_peers = list(self._held_idle_peers)
            self._held_idle_peers.clear()
            for p in old_peers:
                try:
                    p.close()
                except OSError:
                    pass

        for proxy in self.proxies.values():
            pairs = proxy.prepare_restore_inherit_fds(
                allowed_inodes=allowed_inodes,
                nonblock_inodes=nonblock_inodes,
            )
            for client_ino, cli_sock in pairs.items():
                fd = cli_sock.fileno()
                inode_to_sock[client_ino] = cli_sock
                criu_args.extend(["--inherit-fd", f"fd[{fd}]:socket:[{client_ino}]"])
                pass_fds.append(fd)

        # Sleep-mode & cold-boot resilience: synthesize AF_UNIX socketpairs for any remaining
        # allowed inodes that were not reconnected by a stateful proxy.
        if allowed_inodes:
            for missing_ino in sorted(allowed_inodes - set(inode_to_sock.keys())):
                cli_end, peer_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    cli_end.setblocking(not (nonblock_inodes is not None and missing_ino in nonblock_inodes))
                except OSError:
                    pass
                if keepalive_inodes is not None and missing_ino in keepalive_inodes:
                    try:
                        peer_end.setblocking(False)
                    except OSError:
                        pass
                    self._held_idle_peers.append(peer_end)
                else:
                    try:
                        peer_end.close()
                    except OSError:
                        pass
                fd = cli_end.fileno()
                inode_to_sock[missing_ino] = cli_end
                criu_args.extend(["--inherit-fd", f"fd[{fd}]:socket:[{missing_ino}]"])
                pass_fds.append(fd)

        return inode_to_sock, criu_args, pass_fds

    def start_fd_handoff_server(
        self,
        inode_to_sock: Dict[int, socket.socket],
        handoff_path: Optional[Path] = None,
    ) -> Tuple[Path, threading.Thread]:
        """Serve `{inode: fd}` over SCM_RIGHTS to one privileged CRIU restore helper connection."""
        path = handoff_path or (self.session_dir / "fd-handoff.sock")
        if path.exists():
            path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        os.chmod(path, 0o600)
        srv.listen(1)
        srv.settimeout(30.0)

        def _serve() -> None:
            try:
                conn, _ = srv.accept()
                try:
                    inodes = sorted(inode_to_sock.keys())
                    fds = [inode_to_sock[ino].fileno() for ino in inodes]
                    payload = json.dumps({"inodes": inodes}).encode("utf-8")
                    _send_with_fds(conn, payload, fds)
                    # Wait for helper EOF so fds remain referenced until received
                    conn.settimeout(15.0)
                    try:
                        conn.recv(16)
                    except OSError:
                        pass
                finally:
                    conn.close()
            except OSError:
                pass
            finally:
                srv.close()
                for s in inode_to_sock.values():
                    try:
                        s.close()
                    except OSError:
                        pass
                if path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass

        thread = threading.Thread(target=_serve, name="FdHandoffServer", daemon=True)
        thread.start()
        return path, thread

    def resume_all(self) -> None:
        for proxy in self.proxies.values():
            proxy.resume_after_restore()

    def stop_all(self) -> None:
        peers = list(self._held_idle_peers)
        self._held_idle_peers.clear()
        for p in peers:
            try:
                p.close()
            except OSError:
                pass
        proxies = list(self.proxies.values())
        self.proxies.clear()
        for proxy in proxies:
            proxy.stop()
        self._started = False
        if self.session_dir.exists():
            shutil.rmtree(self.session_dir, ignore_errors=True)


def receive_handoff_fds(handoff_path: Path, timeout: float = 15.0) -> Tuple[List[int], List[int]]:
    """Client side for a privileged CRIU helper: receive `(inodes, inheritable_fds)` over SCM_RIGHTS."""
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cli.settimeout(timeout)
    cli.connect(str(handoff_path))
    try:
        data, fds = _recv_with_fds(cli)
        meta = json.loads(data.decode("utf-8"))
        inodes: List[int] = [int(x) for x in meta.get("inodes", [])]
        if len(inodes) != len(fds):
            _close_fds(fds)
            raise RuntimeError(f"FD handoff mismatch: expected {len(inodes)} fds, received {len(fds)}")
        for fd in fds:
            os.set_inheritable(fd, True)
        return inodes, fds
    finally:
        cli.close()
