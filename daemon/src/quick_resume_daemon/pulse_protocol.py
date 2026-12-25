"""Stateful PulseAudio native protocol observer, serializer & cold-boot reconnecting proxy.

Allows CRIU-checkpointed Proton/Wine (`winepulse.drv`) and native Linux (`libpulse` /
SDL2 / OpenAL / FMOD) games to survive a FULL system reboot or shutdown + power-on
without hitting `PA_CONTEXT_FAILED` (`EOF`), losing game audio, or deadlocking
WASAPI / FMOD audio threads!

How it works:
  1. Same-boot operation (`translating=False`):
     - Zero-modification passthrough (raw bytes + SCM_RIGHTS fds forwarded verbatim).
     - Non-invasively parses 20-byte PulseAudio `pstream` frames on a shadow buffer to track:
       * `PA_COMMAND_AUTH` (protocol version & flags)
       * `PA_COMMAND_SET_CLIENT_NAME` (client proplist & assigned `client_index`)
       * `PA_COMMAND_SUBSCRIBE` (subscription mask)
       * Live playback & record streams (`PA_COMMAND_CREATE_PLAYBACK_STREAM` /
         `PA_COMMAND_CREATE_RECORD_STREAM`, `DELETE_*`, `CORK_*`, `SET_SINK_INPUT_VOLUME`,
         `SET_SINK_INPUT_MUTE`, and `GET_PLAYBACK_LATENCY` monotonic `write_index`/`read_index`).
  2. Cold-boot reconnect (`cold_reconnect_from_state()`):
     - Connects fresh upstream sockets to the new boot's `/run/user/<uid>/pulse/native`
       using the new boot's `~/.config/pulse/cookie`.
     - Replays `AUTH` (with SHM/MEMFD flags cleared for pure inline PCM continuity),
       `SET_CLIENT_NAME`, `SUBSCRIBE`, and every live playback/record stream (sanitizing
       stale numeric sink/source indices to `PA_INVALID_INDEX` so audio routes cleanly to
       the new boot's default output device) plus cork/volume/mute state.
     - Builds per-channel bidirectional translation maps (`old_channel <-> new_channel`,
       `old_stream_idx <-> new_stream_idx`, `old_client_idx <-> new_client_idx`) and
       monotonic latency index offsets (`write_index_bias`, `read_index_bias`).
     - Activates `translating=True` and kicks `libpulse` with a fresh `PA_COMMAND_REQUEST`
       so `winepulse.drv` / `audio_client_ma` resumes audio playback seamlessly!
"""

from __future__ import annotations

import base64
import errno
import os
import socket
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .wayland_proxy import UnixStreamProxy, _ProxyChannel, _close_fds, _recv_with_fds

# PulseAudio native protocol constants (verified against SteamOS pipewire-pulse)
_PA_INVALID_INDEX = 0xFFFFFFFF
_PA_PSTREAM_CTRL_CHANNEL = 0xFFFFFFFF
_PA_HEADER_LEN = 20

_PA_CMD_ERROR = 0
_PA_CMD_TIMEOUT = 1
_PA_CMD_REPLY = 2
_PA_CMD_CREATE_PLAYBACK_STREAM = 3
_PA_CMD_DELETE_PLAYBACK_STREAM = 4
_PA_CMD_CREATE_RECORD_STREAM = 5
_PA_CMD_DELETE_RECORD_STREAM = 6
_PA_CMD_AUTH = 8
_PA_CMD_SET_CLIENT_NAME = 9
_PA_CMD_DRAIN_PLAYBACK_STREAM = 12
_PA_CMD_GET_PLAYBACK_LATENCY = 14
_PA_CMD_GET_SINK_INPUT_INFO = 29
_PA_CMD_SUBSCRIBE = 35
_PA_CMD_SET_SINK_INPUT_VOLUME = 37
_PA_CMD_CORK_PLAYBACK_STREAM = 41
_PA_CMD_FLUSH_PLAYBACK_STREAM = 42
_PA_CMD_TRIGGER_PLAYBACK_STREAM = 43
_PA_CMD_SET_PLAYBACK_STREAM_NAME = 46
_PA_CMD_SET_RECORD_STREAM_NAME = 47
_PA_CMD_KILL_SINK_INPUT = 49
_PA_CMD_GET_RECORD_LATENCY = 57
_PA_CMD_CORK_RECORD_STREAM = 58
_PA_CMD_FLUSH_RECORD_STREAM = 59
_PA_CMD_PREBUF_PLAYBACK_STREAM = 60
_PA_CMD_REQUEST = 61
_PA_CMD_OVERFLOW = 62
_PA_CMD_UNDERFLOW = 63
_PA_CMD_PLAYBACK_STREAM_KILLED = 64
_PA_CMD_RECORD_STREAM_KILLED = 65
_PA_CMD_SUBSCRIBE_EVENT = 66
_PA_CMD_MOVE_SINK_INPUT = 67
_PA_CMD_SET_SINK_INPUT_MUTE = 69
_PA_CMD_SET_PLAYBACK_STREAM_BUFFER_ATTR = 72
_PA_CMD_SET_RECORD_STREAM_BUFFER_ATTR = 73
_PA_CMD_UPDATE_PLAYBACK_STREAM_SAMPLE_RATE = 74
_PA_CMD_UPDATE_RECORD_STREAM_SAMPLE_RATE = 75
_PA_CMD_PLAYBACK_STREAM_SUSPENDED = 76
_PA_CMD_RECORD_STREAM_SUSPENDED = 77
_PA_CMD_PLAYBACK_STREAM_MOVED = 78
_PA_CMD_RECORD_STREAM_MOVED = 79
_PA_CMD_UPDATE_RECORD_STREAM_PROPLIST = 80
_PA_CMD_UPDATE_PLAYBACK_STREAM_PROPLIST = 81
_PA_CMD_REMOVE_RECORD_STREAM_PROPLIST = 83
_PA_CMD_REMOVE_PLAYBACK_STREAM_PROPLIST = 84
_PA_CMD_STARTED = 86
_PA_CMD_PLAYBACK_STREAM_EVENT = 92
_PA_CMD_RECORD_STREAM_EVENT = 93
_PA_CMD_PLAYBACK_BUFFER_ATTR_CHANGED = 94
_PA_CMD_RECORD_BUFFER_ATTR_CHANGED = 95

# Client->Server commands whose first argument (byte offset 10) is `L + u32(channel)`
_C2S_CHANNEL_FIRST_ARG_CMDS = {
    _PA_CMD_DELETE_PLAYBACK_STREAM,
    _PA_CMD_DELETE_RECORD_STREAM,
    _PA_CMD_DRAIN_PLAYBACK_STREAM,
    _PA_CMD_GET_PLAYBACK_LATENCY,
    _PA_CMD_CORK_PLAYBACK_STREAM,
    _PA_CMD_FLUSH_PLAYBACK_STREAM,
    _PA_CMD_TRIGGER_PLAYBACK_STREAM,
    _PA_CMD_SET_PLAYBACK_STREAM_NAME,
    _PA_CMD_SET_RECORD_STREAM_NAME,
    _PA_CMD_GET_RECORD_LATENCY,
    _PA_CMD_CORK_RECORD_STREAM,
    _PA_CMD_FLUSH_RECORD_STREAM,
    _PA_CMD_PREBUF_PLAYBACK_STREAM,
    _PA_CMD_SET_PLAYBACK_STREAM_BUFFER_ATTR,
    _PA_CMD_SET_RECORD_STREAM_BUFFER_ATTR,
    _PA_CMD_UPDATE_PLAYBACK_STREAM_SAMPLE_RATE,
    _PA_CMD_UPDATE_RECORD_STREAM_SAMPLE_RATE,
    _PA_CMD_UPDATE_RECORD_STREAM_PROPLIST,
    _PA_CMD_UPDATE_PLAYBACK_STREAM_PROPLIST,
    _PA_CMD_REMOVE_RECORD_STREAM_PROPLIST,
    _PA_CMD_REMOVE_PLAYBACK_STREAM_PROPLIST,
}

# Client->Server commands whose first argument (byte offset 10) is `L + u32(stream_idx)`
_C2S_SIDX_FIRST_ARG_CMDS = {
    _PA_CMD_GET_SINK_INPUT_INFO,
    _PA_CMD_SET_SINK_INPUT_VOLUME,
    _PA_CMD_KILL_SINK_INPUT,
    _PA_CMD_MOVE_SINK_INPUT,
    _PA_CMD_SET_SINK_INPUT_MUTE,
}

# Server->Client event commands whose first argument (byte offset 10) is `L + u32(channel)`
_S2C_CHANNEL_FIRST_ARG_CMDS = {
    _PA_CMD_REQUEST,
    _PA_CMD_OVERFLOW,
    _PA_CMD_UNDERFLOW,
    _PA_CMD_PLAYBACK_STREAM_KILLED,
    _PA_CMD_RECORD_STREAM_KILLED,
    _PA_CMD_PLAYBACK_STREAM_SUSPENDED,
    _PA_CMD_RECORD_STREAM_SUSPENDED,
    _PA_CMD_PLAYBACK_STREAM_MOVED,
    _PA_CMD_RECORD_STREAM_MOVED,
    _PA_CMD_STARTED,
    _PA_CMD_PLAYBACK_STREAM_EVENT,
    _PA_CMD_RECORD_STREAM_EVENT,
    _PA_CMD_PLAYBACK_BUFFER_ATTR_CHANGED,
    _PA_CMD_RECORD_BUFFER_ATTR_CHANGED,
}


# Unsolicited server->client notifications safe to drop while the game is suspended on disk.
# Dropping these (along with non-control record PCM frames) prevents multi-hour same-boot
# sleeps from accumulating 30+ MB of stale frames that overflow libpulse's pa_mempool on wake
# (`Assertion 'pa_atomic_load(&b->pool->stat.allocated_size) >= (int) b->length' failed`).
_PA_PAUSED_DROP_CTRL_CMDS = {
    _PA_CMD_REQUEST,
    _PA_CMD_OVERFLOW,
    _PA_CMD_UNDERFLOW,
    _PA_CMD_SUBSCRIBE_EVENT,
    _PA_CMD_STARTED,
}


def _tag_u32(val: int) -> bytes:
    return b"L" + struct.pack(">I", int(val) & 0xFFFFFFFF)


def _tag_bool(val: bool) -> bytes:
    return b"1" if val else b"0"


def _tag_arb(data: bytes) -> bytes:
    return b"x" + struct.pack(">I", len(data)) + data


def _pack_pstream_frame(channel: int, payload: bytes, offset_hi: int = 0, offset_lo: int = 0, flags: int = 0) -> bytes:
    hdr = struct.pack(
        ">IIIII",
        len(payload),
        int(channel) & 0xFFFFFFFF,
        int(offset_hi) & 0xFFFFFFFF,
        int(offset_lo) & 0xFFFFFFFF,
        int(flags) & 0xFFFFFFFF,
    )
    return hdr + payload


def _pop_complete_pstream_frame(buf: bytearray) -> Optional[Tuple[int, int, int, int, bytes]]:
    """Pop one complete `(channel, offset_hi, offset_lo, flags, payload)` from `buf`."""
    if len(buf) < _PA_HEADER_LEN:
        return None
    length, channel, ohi, olo, flags = struct.unpack_from(">IIIII", buf, 0)
    total = _PA_HEADER_LEN + length
    if length > 64 * 1024 * 1024:
        # Defensive guard against corrupted framing
        return None
    if len(buf) < total:
        return None
    payload = bytes(buf[_PA_HEADER_LEN:total])
    del buf[:total]
    return (channel, ohi, olo, flags, payload)


def _parse_ctrl_header(payload: bytes) -> Optional[Tuple[int, int]]:
    """Parse `(cmd, tag)` from the leading 10 bytes of a control packet tagstruct."""
    if len(payload) < 10 or payload[0] != ord("L") or payload[5] != ord("L"):
        return None
    cmd = struct.unpack_from(">I", payload, 1)[0]
    tag = struct.unpack_from(">I", payload, 6)[0]
    return (cmd, tag)


def _read_tag_u32(data: bytes, off: int) -> Optional[Tuple[int, int]]:
    if off + 5 <= len(data) and data[off] == ord("L"):
        return (struct.unpack_from(">I", data, off + 1)[0], off + 5)
    return None


def _skip_tag_item(data: bytes, off: int) -> Optional[int]:
    """Skip one PulseAudio tagstruct item starting at `off`, returning new offset or None."""
    n = len(data)
    if off >= n:
        return None
    t = data[off]
    if t == ord("L") or t == ord("V"):  # u32 / volume
        return off + 5 if off + 5 <= n else None
    if t in (ord("U"), ord("R"), ord("r"), ord("T")):  # usec / u64 / s64 / timeval
        return off + 9 if off + 9 <= n else None
    if t == ord("8"):  # u8
        return off + 2 if off + 2 <= n else None
    if t in (ord("1"), ord("0"), ord("N")):  # bool / null-string
        return off + 1
    if t == ord("t"):  # NUL-terminated string
        nul = data.find(b"\x00", off + 1)
        return (nul + 1) if nul >= 0 else None
    if t == ord("x"):  # arbitrary bytes
        if off + 5 > n:
            return None
        alen = struct.unpack_from(">I", data, off + 1)[0]
        end = off + 5 + alen
        return end if end <= n else None
    if t == ord("a"):  # sample_spec: u8 fmt + u8 ch + u32 rate
        return off + 7 if off + 7 <= n else None
    if t == ord("m"):  # channel_map: u8 n + n*u8
        if off + 2 > n:
            return None
        cnt = data[off + 1]
        end = off + 2 + cnt
        return end if end <= n else None
    if t == ord("v"):  # cvolume: u8 n + n*u32
        if off + 2 > n:
            return None
        cnt = data[off + 1]
        end = off + 2 + cnt * 4
        return end if end <= n else None
    if t == ord("P"):  # proplist: repeated (t, L, x) until N
        cur = off + 1
        while cur < n:
            if data[cur] == ord("N"):
                return cur + 1
            cur = _skip_tag_item(data, cur)
            if cur is None:
                return None
            cur = _skip_tag_item(data, cur)
            if cur is None:
                return None
            cur = _skip_tag_item(data, cur)
            if cur is None:
                return None
        return None
    if t == ord("f"):  # format_info: u8 encoding + proplist
        if off + 2 > n:
            return None
        return _skip_tag_item(data, off + 2)
    return None


def _parse_create_stream_summary(args_bytes: bytes) -> Dict[str, Any]:
    """Extract human-readable `(fmt, channels, rate, sink_name, start_corked)` from CREATE_*_STREAM args."""
    out: Dict[str, Any] = {}
    if len(args_bytes) >= 7 and args_bytes[0] == ord("a"):
        out["fmt"] = args_bytes[1]
        out["channels"] = args_bytes[2]
        out["rate"] = struct.unpack_from(">I", args_bytes, 3)[0]
    off = _skip_tag_item(args_bytes, 0)  # sample_spec
    if off is None:
        return out
    off = _skip_tag_item(args_bytes, off)  # channel_map
    if off is None:
        return out
    off = _skip_tag_item(args_bytes, off)  # sink_index
    if off is None or off >= len(args_bytes):
        return out
    if args_bytes[off] == ord("t"):
        nul = args_bytes.find(b"\x00", off + 1)
        if nul >= 0:
            out["sink_name"] = args_bytes[off + 1 : nul].decode("utf-8", errors="replace")
            off = nul + 1
    elif args_bytes[off] == ord("N"):
        out["sink_name"] = None
        off += 1
    else:
        return out
    off = _skip_tag_item(args_bytes, off)  # maxlength
    if off is not None and off < len(args_bytes):
        if args_bytes[off] == ord("1"):
            out["start_corked"] = True
        elif args_bytes[off] == ord("0"):
            out["start_corked"] = False
    return out


def _sanitize_create_stream_args(
    args_bytes: bytes,
    reset_device_name: bool = True,
    force_start_corked: bool = False,
) -> bytes:
    """In `CREATE_PLAYBACK_STREAM` / `CREATE_RECORD_STREAM` args (after cmd+tag),
    reset stale previous-boot numeric `sink_index`/`source_index` to `PA_INVALID_INDEX`
    (`0xFFFFFFFF`) — and for playback streams, also clear any pinned `sink_name` string
    to `PA_TAG_STRING_NULL` (`N`) so the stream ALWAYS routes to the new boot's active
    default output device (even if HDMI ports or USB DACs shifted across reboots!).

    When `force_start_corked=True`, also forces item 5 (`corked`) to `1` (`True`) so a
    cold-boot recreated playback stream stays corked during `criu restore` + `THAW` and
    never advances `read_index` ahead of `write_index` before the game unfreezes!

    Wire layout at offset 0 of args_bytes:
      item 0: `a` (sample_spec)
      item 1: `m` (channel_map)
      item 2: `L` (sink_index / source_index)
      item 3: `t` or `N` (sink_name / source_name)
      item 4: `L` (maxlength)
      item 5: `1` or `0` (corked)
    """
    off = _skip_tag_item(args_bytes, 0)  # sample_spec
    if off is None:
        return args_bytes
    off = _skip_tag_item(args_bytes, off)  # channel_map
    if off is None:
        return args_bytes
    if off + 5 <= len(args_bytes) and args_bytes[off] == ord("L"):
        buf = bytearray(args_bytes)
        struct.pack_into(">I", buf, off + 1, _PA_INVALID_INDEX)
        name_off = off + 5
        if reset_device_name and name_off < len(buf) and buf[name_off] == ord("t"):
            name_end = _skip_tag_item(bytes(buf), name_off)
            if name_end is not None:
                buf[name_off:name_end] = b"N"
        if force_start_corked:
            cur_bytes = bytes(buf)
            after_name = _skip_tag_item(cur_bytes, name_off)  # item 3: sink_name
            if after_name is not None:
                cork_off = _skip_tag_item(cur_bytes, after_name)  # item 4: maxlength
                if cork_off is not None and cork_off < len(buf) and buf[cork_off] in (ord("0"), ord("1")):
                    buf[cork_off] = ord("1")
        return bytes(buf)
    return args_bytes


def _parse_latency_reply_indices(payload: bytes) -> Optional[Tuple[int, int, int, int]]:
    """Locate `(write_idx_off, write_idx, read_idx_off, read_idx)` inside a `GET_PLAYBACK_LATENCY` reply.

    Reply layout after `L(cmd=2) L(tag)` (offset 10):
      U(sink_usec), U(source_usec), 0/1(playing), T(client_tv), T(server_tv),
      R(write_index: s64), R(read_index: s64), ...
    """
    off = 10
    for _ in range(5):  # skip U, U, bool, T, T
        nxt = _skip_tag_item(payload, off)
        if nxt is None:
            return None
        off = nxt
    if off + 18 > len(payload):
        return None
    if payload[off] != ord("r") or payload[off + 9] != ord("r"):
        return None
    w_off = off + 1
    r_off = off + 10
    w_idx = struct.unpack_from(">q", payload, w_off)[0]
    r_idx = struct.unpack_from(">q", payload, r_off)[0]
    return (w_off, w_idx, r_off, r_idx)


def _read_pulse_cookie(uid: Optional[int] = None) -> bytes:
    """Read the current boot's 256-byte PulseAudio cookie (or 256 NUL bytes for PipeWire-Pulse)."""
    candidates: List[Path] = []
    env_cookie = (os.environ.get("PULSE_COOKIE") or "").strip()
    if env_cookie:
        candidates.append(Path(env_cookie))
    candidates.append(Path.home() / ".config" / "pulse" / "cookie")
    candidates.append(Path.home() / ".pulse-cookie")
    if uid is not None:
        candidates.append(Path(f"/run/user/{uid}/pulse/cookie"))
    for p in candidates:
        try:
            if p.is_file():
                raw = p.read_bytes()
                if len(raw) == 256:
                    return raw
        except OSError:
            pass
    return b"\x00" * 256


def _recv_exact_blocking(sock: socket.socket, n: int, timeout: float = 3.0) -> bytes:
    sock.settimeout(timeout)
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"EOF while reading {n} bytes from PulseAudio server (got {len(buf)})")
        buf.extend(chunk)
    return bytes(buf)


def _read_one_pstream_frame_blocking(sock: socket.socket, timeout: float = 3.0) -> Tuple[int, int, int, int, bytes]:
    hdr = _recv_exact_blocking(sock, _PA_HEADER_LEN, timeout=timeout)
    length, channel, ohi, olo, flags = struct.unpack(">IIIII", hdr)
    payload = _recv_exact_blocking(sock, length, timeout=timeout) if length > 0 else b""
    return (channel, ohi, olo, flags, payload)


@dataclass
class _PulseStreamState:
    direction: str  # "playback" or "record"
    old_channel: int
    old_stream_idx: int
    create_args: bytes  # raw tagstruct bytes after (cmd, tag)
    corked: Optional[bool] = None
    volume_args: Optional[bytes] = None  # raw args after (cmd, tag, sidx) for SET_SINK_INPUT_VOLUME
    mute_val: Optional[bool] = None
    last_write_index: int = 0
    last_read_index: int = 0
    pcm_bytes_since_latency: int = 0
    # Mirror of libpulse's signed `int64_t s->requested_bytes` (`pa_stream_writable_size`
    # clamps `< 0` to `0`, while winepulse's `pulse_write_index_catchup` writes silence
    # unconditionally and can permanently trap `s->requested_bytes < 0`!).
    est_requested_bytes: int = 0
    requested_bytes_known: bool = False


@dataclass
class _PulseChannelProto:
    channel_id: int
    c2u_buf: bytearray = field(default_factory=bytearray)
    u2c_buf: bytearray = field(default_factory=bytearray)

    # Observed handshake & session state (client-facing / original-boot ID space)
    auth_done: bool = False
    auth_version_flags: int = 35
    set_client_name_args: Optional[bytes] = None
    old_client_idx: Optional[int] = None
    subscribe_mask: Optional[int] = None

    # old_channel -> _PulseStreamState
    streams: Dict[int, _PulseStreamState] = field(default_factory=dict)
    # old_stream_idx -> old_channel
    sidx_to_chan: Dict[int, int] = field(default_factory=dict)
    # pending requests by tag -> (kind, meta)
    pending_obs: Dict[int, Tuple[str, Any]] = field(default_factory=dict)
    # ALL in-flight client->server control requests awaiting REPLY/ERROR:
    # tag -> (cmd, raw_client_payload). Preserved across cold boot so libpulse/winepulse
    # NEVER stalls forever waiting for an orphaned in-flight GET_PLAYBACK_LATENCY / CORK tag!
    pending_inflight: Dict[int, Tuple[int, bytes]] = field(default_factory=dict)
    # Requests whose REPLY/ERROR arrived AFTER pause_for_checkpoint() while buffered in
    # `ch.buffered_from_upstream` (never delivered to the frozen game before `criu dump`):
    # - `paused_inflight`: latency queries to re-issue fresh against Boot 2's pipewire-pulse.
    # - `paused_u2c_replies`: non-latency replies (already in client-space frame bytes) to
    #   re-deliver directly into Boot 2's `buffered_from_upstream`.
    # Cleared on `resume_after_restore()` so same-boot resume delivers them once cleanly.
    paused_inflight: Dict[int, Tuple[int, bytes]] = field(default_factory=dict)
    paused_u2c_replies: Dict[int, bytes] = field(default_factory=dict)

    # Active cold-boot translation tables (only when translating=True)
    translating: bool = False
    new_client_idx: Optional[int] = None
    chan_c2s: Dict[int, int] = field(default_factory=dict)
    chan_s2c: Dict[int, int] = field(default_factory=dict)
    sidx_c2s: Dict[int, int] = field(default_factory=dict)
    sidx_s2c: Dict[int, int] = field(default_factory=dict)
    # old_channel -> (write_index_bias, read_index_bias)
    latency_bias: Dict[int, Tuple[int, int]] = field(default_factory=dict)
    # pending requests during translation by tag -> (kind, meta)
    pending_trans: Dict[int, Tuple[str, Any]] = field(default_factory=dict)
    # Paused-mode u2c frame filtering state (prevents unbounded RAM/memblock storms on long sleeps!)
    u2c_paused_filtering: bool = False
    u2c_already_sent: int = 0
    paused_dropped_requests: Set[int] = field(default_factory=set)
    paused_dropped_request_bytes: Dict[int, int] = field(default_factory=dict)
    paused_dropped_frames: int = 0
    paused_dropped_bytes: int = 0
    # Proxy-internal auto-cork / auto-uncork state & frame-aligned synthetic u2c injections
    private_tags: Set[int] = field(default_factory=set)
    next_private_tag: int = 0x7F100001
    proxy_corked_streams: Set[int] = field(default_factory=set)
    pending_u2c_injections: List[bytes] = field(default_factory=list)
    # Lightweight PCM non-zero activity counters (distinguishes silent app PCM vs PipeWire sink mute!)
    pcm_frames_total: int = 0
    pcm_frames_nonzero: int = 0


class PulseProtocolProxy(UnixStreamProxy):
    """Stateful PulseAudio proxy supporting zero-overhead same-boot passthrough AND cold-boot reconnect."""

    def __init__(
        self,
        upstream_path: Path,
        listen_path: Path,
        name: str = "PulseProxy",
        uid: Optional[int] = None,
    ) -> None:
        super().__init__(upstream_path=upstream_path, listen_path=listen_path, name=name)
        self._uid = os.getuid() if uid is None else int(uid)
        self._protos: Dict[int, _PulseChannelProto] = {}

    def _ensure_proto_locked(self, cid: int) -> _PulseChannelProto:
        proto = self._protos.get(cid)
        if proto is None:
            proto = _PulseChannelProto(channel_id=cid)
            self._protos[cid] = proto
        return proto

    # ------------------------------------------------------------------
    # Override UnixStreamProxy I/O hooks
    # ------------------------------------------------------------------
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
                        self._protos.pop(cid, None)
            return

        with self._lock:
            ch = self._channels.get(cid)
            if ch is None or ch.upstream_sock is None:
                _close_fds(fds)
                return
            proto = self._ensure_proto_locked(cid)
            if proto.translating:
                out_data = self._process_c2u_translating_locked(proto, data)
                if out_data or fds:
                    ch.buffered_from_client.append((out_data, fds))
                    self._flush_c2u_locked(ch)
            else:
                try:
                    self._observe_c2u_locked(proto, data)
                except Exception:
                    proto.c2u_buf.clear()
                ch.buffered_from_client.append((data, fds))
                self._flush_c2u_locked(ch)
            # If a client catchup write drove `s->requested_bytes < 0` and we are on a clean u2c
            # frame boundary, deliver the compensatory PA_COMMAND_REQUEST immediately!
            if (
                proto.pending_u2c_injections
                and not self._paused
                and ch.client_sock is not None
                and (proto.translating or len(proto.u2c_buf) == 0)
            ):
                for inj in proto.pending_u2c_injections:
                    ch.buffered_from_upstream.append((inj, []))
                proto.pending_u2c_injections.clear()
                self._flush_u2c_locked(ch)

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
                    self._protos.pop(cid, None)
            return

        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                _close_fds(fds)
                return
            proto = self._ensure_proto_locked(cid)
            is_paused_now = self._paused or paused
            if is_paused_now:
                if not proto.u2c_paused_filtering:
                    proto.u2c_paused_filtering = True
                    proto.u2c_already_sent = 0 if proto.translating else len(proto.u2c_buf)
                try:
                    out_data = self._process_u2c_paused_locked(proto, data)
                except Exception:
                    proto.u2c_buf.clear()
                    proto.u2c_already_sent = 0
                    out_data = b""
                if out_data:
                    ch.buffered_from_upstream.append((out_data, fds))
                elif fds:
                    _close_fds(fds)
            elif proto.translating:
                out_data = self._process_u2c_translating_locked(proto, data)
                if proto.pending_u2c_injections:
                    out_data = out_data + b"".join(proto.pending_u2c_injections)
                    proto.pending_u2c_injections.clear()
                if out_data or fds:
                    ch.buffered_from_upstream.append((out_data, fds))
                    self._flush_u2c_locked(ch)
            elif proto.private_tags or proto.pending_u2c_injections:
                try:
                    out_data = self._process_u2c_filtered_passthrough_locked(proto, data)
                except Exception:
                    proto.u2c_buf.clear()
                    proto.private_tags.clear()
                    proto.pending_u2c_injections.clear()
                    out_data = data
                if out_data or fds:
                    ch.buffered_from_upstream.append((out_data, fds))
                    self._flush_u2c_locked(ch)
            else:
                try:
                    self._observe_u2c_locked(proto, data)
                except Exception:
                    proto.u2c_buf.clear()
                ch.buffered_from_upstream.append((data, fds))
                self._flush_u2c_locked(ch)

    def _drain_client_to_upstream_locked(self, ch: _ProxyChannel) -> None:
        cli = ch.client_sock
        if cli is None or ch.upstream_sock is None:
            return
        proto = self._ensure_proto_locked(ch.channel_id)
        while True:
            try:
                data, fds = _recv_with_fds(cli)
            except OSError:
                break
            if not data and not fds:
                break
            if proto.translating:
                out_data = self._process_c2u_translating_locked(proto, data)
                if out_data or fds:
                    ch.buffered_from_client.append((out_data, fds))
            else:
                try:
                    self._observe_c2u_locked(proto, data)
                except Exception:
                    proto.c2u_buf.clear()
                ch.buffered_from_client.append((data, fds))
        self._flush_c2u_locked(ch)

    # ------------------------------------------------------------------
    # Observation (Zero-Modification Same-Boot Tap) & Paused Filtering
    # ------------------------------------------------------------------
    def _send_proxy_cork_locked(
        self, ch: _ProxyChannel, proto: _PulseChannelProto, old_ch: int, cork: bool
    ) -> bool:
        """Send a proxy-internal `PA_COMMAND_CORK_PLAYBACK_STREAM` directly to upstream.

        Uses a high private tag (`>= 0x7F100001`) whose REPLY/ERROR is intercepted and dropped
        by the proxy so the game's `libpulse` never sees unexpected replies. Only sends on a
        clean client->upstream frame boundary (`len(proto.c2u_buf) == 0`).
        """
        if ch.upstream_sock is None or len(proto.c2u_buf) != 0:
            return False
        srv_ch = proto.chan_c2s.get(old_ch, old_ch) if proto.translating else old_ch
        ptag = proto.next_private_tag
        proto.next_private_tag += 1
        if proto.next_private_tag > 0x7FFFFFF0:
            proto.next_private_tag = 0x7F100001
        proto.private_tags.add(ptag)
        payload = (
            _tag_u32(_PA_CMD_CORK_PLAYBACK_STREAM)
            + _tag_u32(ptag)
            + _tag_u32(srv_ch)
            + _tag_bool(bool(cork))
        )
        ch.buffered_from_client.append((_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, payload), []))
        self._flush_c2u_locked(ch)
        return True

    def pause_for_checkpoint(self, peer_map: Optional[Dict[int, int]] = None) -> None:
        super().pause_for_checkpoint(peer_map=peer_map)
        with self._lock:
            for cid, ch in self._channels.items():
                if ch.upstream_sock is None:
                    continue
                proto = self._ensure_proto_locked(cid)
                if not proto.u2c_paused_filtering:
                    proto.u2c_paused_filtering = True
                    proto.u2c_already_sent = 0 if proto.translating else len(proto.u2c_buf)
                proto.paused_dropped_requests.clear()
                proto.paused_dropped_request_bytes.clear()
                proto.paused_dropped_frames = 0
                proto.paused_dropped_bytes = 0
                # Auto-cork every active (uncorked) playback stream on upstream pipewire-pulse
                # while the game is suspended on disk! This freezes `read_index` in place so
                # winepulse's `pulse_write_index_catchup()` NEVER writes a huge silence burst
                # on resume that drives libpulse's signed `s->requested_bytes` permanently < 0!
                for old_ch in sorted(proto.streams):
                    st = proto.streams[old_ch]
                    if st.direction == "playback" and not st.corked and old_ch not in proto.proxy_corked_streams:
                        if self._send_proxy_cork_locked(ch, proto, old_ch, True):
                            proto.proxy_corked_streams.add(old_ch)

    def _process_u2c_filtered_passthrough_locked(self, proto: _PulseChannelProto, data: bytes) -> bytes:
        """Frame-aligned passthrough used briefly while draining proxy-internal private-tag replies
        or flushing pending synthetic `PA_COMMAND_REQUEST` credit injections."""
        if not data:
            return b""
        proto.u2c_buf.extend(data)
        out_parts: List[bytes] = []
        while True:
            frame = _pop_complete_pstream_frame(proto.u2c_buf)
            if frame is None:
                break
            chan, ohi, olo, flags, payload = frame
            if chan == _PA_PSTREAM_CTRL_CHANNEL:
                hdr = _parse_ctrl_header(payload)
                if hdr is not None and hdr[0] in (_PA_CMD_REPLY, _PA_CMD_ERROR) and hdr[1] in proto.private_tags:
                    proto.private_tags.discard(hdr[1])
                    continue
            self._record_u2c_frame_locked(proto, chan, payload, ohi=ohi, olo=olo, flags=flags)
            out_parts.append(_pack_pstream_frame(chan, payload, ohi, olo, flags))
            if proto.pending_u2c_injections:
                out_parts.extend(proto.pending_u2c_injections)
                proto.pending_u2c_injections.clear()
        return b"".join(out_parts)

    def _process_u2c_paused_locked(self, proto: _PulseChannelProto, data: bytes) -> bytes:
        """Filter server->client PulseAudio frames while suspended on disk.

        Drops continuous record-stream PCM chunks (`chan != 0xFFFFFFFF`) and unsolicited
        streaming/subscription spam (`REQUEST`, `UNDERFLOW`, `OVERFLOW`, `SUBSCRIBE_EVENT`,
        `STARTED`) plus replies to proxy-internal auto-cork tags while preserving 100% exact
        20-byte pstream framing, all client `REPLY`/`ERROR` frames, and structural notifications.
        """
        if not data:
            return b""
        proto.u2c_buf.extend(data)
        out_parts: List[bytes] = []
        while True:
            frame = _pop_complete_pstream_frame(proto.u2c_buf)
            if frame is None:
                break
            chan, ohi, olo, flags, payload = frame
            # Swallow replies to proxy-internal auto-cork commands BEFORE recording or forwarding!
            if chan == _PA_PSTREAM_CTRL_CHANNEL and proto.u2c_already_sent == 0:
                raw_hdr = _parse_ctrl_header(payload)
                if raw_hdr is not None and raw_hdr[0] in (_PA_CMD_REPLY, _PA_CMD_ERROR) and raw_hdr[1] in proto.private_tags:
                    proto.private_tags.discard(raw_hdr[1])
                    continue

            if proto.translating:
                frame_bytes = self._translate_u2c_frame_locked(proto, chan, ohi, olo, flags, payload)
                if not frame_bytes:
                    continue
                # After translation, inspect client-space channel/payload
                out_chan = struct.unpack_from(">I", frame_bytes, 4)[0]
                out_payload = frame_bytes[_PA_HEADER_LEN:]
            else:
                self._record_u2c_frame_locked(proto, chan, payload, ohi=ohi, olo=olo, flags=flags)
                frame_bytes = _pack_pstream_frame(chan, payload, ohi, olo, flags)
                out_chan = chan
                out_payload = payload

            # If a partial prefix of this frame was already forwarded to the client BEFORE
            # `pause_for_checkpoint()`, we MUST deliver its unsent suffix to keep framing intact!
            if proto.u2c_already_sent > 0:
                skip = min(proto.u2c_already_sent, len(frame_bytes))
                proto.u2c_already_sent -= skip
                if skip < len(frame_bytes):
                    out_parts.append(frame_bytes[skip:])
                continue

            # Clean frame boundary while paused: drop record PCM chunks & unsolicited event spam
            if out_chan != _PA_PSTREAM_CTRL_CHANNEL:
                proto.paused_dropped_frames += 1
                proto.paused_dropped_bytes += len(frame_bytes)
                continue

            hdr = _parse_ctrl_header(out_payload)
            if hdr is not None and hdr[0] in _PA_PAUSED_DROP_CTRL_CMDS:
                cmd = hdr[0]
                if cmd == _PA_CMD_REQUEST:
                    cinfo = _read_tag_u32(out_payload, 10)
                    if cinfo is not None:
                        rch, nxt = int(cinfo[0]), cinfo[1]
                        proto.paused_dropped_requests.add(rch)
                        ninfo = _read_tag_u32(out_payload, nxt)
                        if ninfo is not None:
                            proto.paused_dropped_request_bytes[rch] = min(
                                65536,
                                proto.paused_dropped_request_bytes.get(rch, 0) + int(ninfo[0]),
                            )
                proto.paused_dropped_frames += 1
                proto.paused_dropped_bytes += len(frame_bytes)
                continue

            out_parts.append(frame_bytes)
        return b"".join(out_parts)

    def resume_after_restore(self) -> None:
        with self._lock:
            for cid, proto in self._protos.items():
                ch = self._channels.get(cid)
                # 1. Auto-uncork every playback stream we corked during pause or cold-boot reconnect
                #    now that the restored game process is actually awake and ready to stream PCM!
                if ch is not None and proto.proxy_corked_streams:
                    for old_ch in sorted(proto.proxy_corked_streams):
                        st = proto.streams.get(old_ch)
                        if st is not None and not st.corked:
                            self._send_proxy_cork_locked(ch, proto, old_ch, False)
                    proto.proxy_corked_streams.clear()

                if proto.u2c_paused_filtering and ch is not None:
                    # 2. If we dropped REQUEST/UNDERFLOW/PCM frames during sleep and we are on a
                    #    clean frame boundary, restore the dropped REQUEST credit (bounded safely)
                    #    so libpulse/winepulse immediately resumes writing audio!
                    if proto.u2c_already_sent == 0:
                        kick_chans: Set[int] = set(proto.paused_dropped_requests)
                        if proto.paused_dropped_frames > 0:
                            for old_ch, st in proto.streams.items():
                                if st.direction == "playback" and not st.corked:
                                    kick_chans.add(old_ch)
                        for old_ch in sorted(kick_chans):
                            st = proto.streams.get(old_ch)
                            if st is not None and (st.direction != "playback" or st.corked):
                                continue
                            dropped_b = proto.paused_dropped_request_bytes.get(old_ch, 0)
                            kick_b = min(max(dropped_b, 16384), 32768) if dropped_b > 0 else 16384
                            kick_payload = (
                                _tag_u32(_PA_CMD_REQUEST)
                                + _tag_u32(_PA_INVALID_INDEX)
                                + _tag_u32(old_ch)
                                + _tag_u32(kick_b)
                            )
                            ch.buffered_from_upstream.append(
                                (_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, kick_payload), [])
                            )
                            if st is not None:
                                st.est_requested_bytes += kick_b
                    # In non-translating mode, if we are NOT keeping `u2c_buf` for private-tag
                    # filtering (or if a partial frame head was already sent), flush the unsent tail.
                    if not proto.translating and len(proto.u2c_buf) > proto.u2c_already_sent:
                        if proto.u2c_already_sent > 0 or not proto.private_tags:
                            ch.buffered_from_upstream.append(
                                (bytes(proto.u2c_buf[proto.u2c_already_sent:]), [])
                            )
                            if proto.u2c_already_sent > 0:
                                proto.u2c_buf.clear()
                proto.u2c_paused_filtering = False
                proto.u2c_already_sent = 0
                proto.paused_dropped_requests.clear()
                proto.paused_dropped_request_bytes.clear()
                proto.paused_inflight.clear()
                proto.paused_u2c_replies.clear()
        super().resume_after_restore()

    def _observe_c2u_locked(self, proto: _PulseChannelProto, data: bytes) -> None:
        if not data:
            return
        proto.c2u_buf.extend(data)
        while True:
            frame = _pop_complete_pstream_frame(proto.c2u_buf)
            if frame is None:
                break
            chan, _ohi, _olo, _flags, payload = frame
            self._record_c2u_frame_locked(proto, chan, payload)

    def _observe_u2c_locked(self, proto: _PulseChannelProto, data: bytes) -> None:
        if not data:
            return
        proto.u2c_buf.extend(data)
        while True:
            frame = _pop_complete_pstream_frame(proto.u2c_buf)
            if frame is None:
                break
            chan, ohi, olo, flags, payload = frame
            self._record_u2c_frame_locked(proto, chan, payload, ohi=ohi, olo=olo, flags=flags)

    def _record_c2u_frame_locked(self, proto: _PulseChannelProto, chan: int, payload: bytes) -> None:
        if chan != _PA_PSTREAM_CTRL_CHANNEL:
            proto.pcm_frames_total += 1
            if payload and payload.strip(b"\x00"):
                proto.pcm_frames_nonzero += 1
            st = proto.streams.get(chan)
            if st is not None:
                plen = len(payload)
                st.pcm_bytes_since_latency += plen
                if st.direction == "playback" and st.requested_bytes_known:
                    st.est_requested_bytes -= plen
                    # Defense against libpulse signed `s->requested_bytes < 0` permanent silence trap:
                    # `winepulse.so`'s `pulse_write_index_catchup()` calls `pa_stream_write(silence_buf)`
                    # without checking `pa_stream_writable_size()`, which can push `s->requested_bytes`
                    # deeply negative and lock `pa_stream_writable_size() == 0` forever! Lifting the
                    # deficit back to 0 guarantees normal game audio never stalls permanently.
                    if st.est_requested_bytes < 0:
                        deficit = min(-st.est_requested_bytes, 8 * 1024 * 1024)
                        st.est_requested_bytes += deficit
                        comp_payload = (
                            _tag_u32(_PA_CMD_REQUEST)
                            + _tag_u32(_PA_INVALID_INDEX)
                            + _tag_u32(st.old_channel)
                            + _tag_u32(deficit)
                        )
                        proto.pending_u2c_injections.append(
                            _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, comp_payload)
                        )
            return

        hdr = _parse_ctrl_header(payload)
        if hdr is None:
            return
        cmd, tag = hdr
        # Track every client->server control request that expects a REPLY/ERROR so if criu dump
        # freezes the process while e.g. GET_PLAYBACK_LATENCY is in flight, cold boot replays it!
        if tag != _PA_INVALID_INDEX and cmd not in (_PA_CMD_AUTH, _PA_CMD_SET_CLIENT_NAME, 10):
            proto.pending_inflight[tag] = (cmd, payload)
            if len(proto.pending_inflight) > 64:
                oldest_tag = next(iter(proto.pending_inflight))
                proto.pending_inflight.pop(oldest_tag, None)
        if cmd == _PA_CMD_AUTH:
            ver_info = _read_tag_u32(payload, 10)
            if ver_info is not None:
                proto.auth_version_flags = ver_info[0]
            proto.pending_obs[tag] = ("auth", None)
        elif cmd == _PA_CMD_SET_CLIENT_NAME:
            proto.set_client_name_args = payload[10:]
            proto.pending_obs[tag] = ("set_client_name", None)
        elif cmd == _PA_CMD_SUBSCRIBE:
            m = _read_tag_u32(payload, 10)
            if m is not None:
                proto.subscribe_mask = m[0]
        elif cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
            proto.pending_obs[tag] = ("create_playback", payload[10:])
        elif cmd == _PA_CMD_CREATE_RECORD_STREAM:
            proto.pending_obs[tag] = ("create_record", payload[10:])
        elif cmd in (_PA_CMD_DELETE_PLAYBACK_STREAM, _PA_CMD_DELETE_RECORD_STREAM):
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                old_ch = cinfo[0]
                st = proto.streams.pop(old_ch, None)
                if st is not None:
                    proto.sidx_to_chan.pop(st.old_stream_idx, None)
        elif cmd in (_PA_CMD_CORK_PLAYBACK_STREAM, _PA_CMD_CORK_RECORD_STREAM):
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                old_ch, nxt = cinfo
                st = proto.streams.get(old_ch)
                if st is not None and nxt < len(payload):
                    if payload[nxt] == ord("1"):
                        st.corked = True
                    elif payload[nxt] == ord("0"):
                        st.corked = False
        elif cmd == _PA_CMD_SET_SINK_INPUT_VOLUME:
            sinfo = _read_tag_u32(payload, 10)
            if sinfo is not None:
                sidx, nxt = sinfo
                old_ch = proto.sidx_to_chan.get(sidx)
                if old_ch is not None and old_ch in proto.streams:
                    proto.streams[old_ch].volume_args = payload[nxt:]
        elif cmd == _PA_CMD_SET_SINK_INPUT_MUTE:
            sinfo = _read_tag_u32(payload, 10)
            if sinfo is not None:
                sidx, nxt = sinfo
                old_ch = proto.sidx_to_chan.get(sidx)
                if old_ch is not None and old_ch in proto.streams and nxt < len(payload):
                    if payload[nxt] == ord("1"):
                        proto.streams[old_ch].mute_val = True
                    elif payload[nxt] == ord("0"):
                        proto.streams[old_ch].mute_val = False
        elif cmd == _PA_CMD_FLUSH_PLAYBACK_STREAM:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                st = proto.streams.get(cinfo[0])
                if st is not None:
                    st.pcm_bytes_since_latency = 0
        elif cmd == _PA_CMD_GET_PLAYBACK_LATENCY:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                proto.pending_obs[tag] = ("get_playback_latency", cinfo[0])

    def _record_u2c_frame_locked(
        self,
        proto: _PulseChannelProto,
        chan: int,
        payload: bytes,
        ohi: int = 0,
        olo: int = 0,
        flags: int = 0,
    ) -> None:
        if chan != _PA_PSTREAM_CTRL_CHANNEL:
            return
        hdr = _parse_ctrl_header(payload)
        if hdr is None:
            return
        cmd, tag = hdr
        if cmd == _PA_CMD_REQUEST and not self._paused:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                old_ch, nxt = cinfo
                ninfo = _read_tag_u32(payload, nxt)
                if ninfo is not None:
                    st = proto.streams.get(old_ch)
                    if st is not None and st.direction == "playback":
                        st.est_requested_bytes += int(ninfo[0])
            return
        if cmd in (_PA_CMD_REPLY, _PA_CMD_ERROR):
            popped = proto.pending_inflight.pop(tag, None)
            if self._paused:
                # Reply arrived AFTER pause_for_checkpoint() while the client is frozen and
                # cannot read `ch.buffered_from_upstream` before criu dump! Preserve it for
                # cold-boot recovery so winepulse.so never stalls with timing_update_in_progress=1.
                if popped is not None and popped[0] in (
                    _PA_CMD_GET_PLAYBACK_LATENCY,
                    _PA_CMD_GET_RECORD_LATENCY,
                ):
                    proto.paused_inflight[tag] = popped
                elif tag != _PA_INVALID_INDEX:
                    proto.paused_u2c_replies[tag] = _pack_pstream_frame(chan, payload, ohi, olo, flags)
                    if len(proto.paused_u2c_replies) > 64:
                        oldest = next(iter(proto.paused_u2c_replies))
                        proto.paused_u2c_replies.pop(oldest, None)
        if cmd == _PA_CMD_ERROR:
            proto.pending_obs.pop(tag, None)
            return
        if cmd != _PA_CMD_REPLY:
            return
        pend = proto.pending_obs.pop(tag, None)
        if pend is None:
            return
        kind, meta = pend
        if kind == "auth":
            proto.auth_done = True
        elif kind == "set_client_name":
            ci = _read_tag_u32(payload, 10)
            if ci is not None:
                proto.old_client_idx = ci[0]
        elif kind in ("create_playback", "create_record"):
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                old_ch, nxt = cinfo
                sinfo = _read_tag_u32(payload, nxt)
                if sinfo is not None:
                    old_sidx, nxt2 = sinfo
                    is_pb = kind == "create_playback"
                    missing_info = _read_tag_u32(payload, nxt2) if is_pb else None
                    create_raw = bytes(meta)
                    summary = _parse_create_stream_summary(create_raw)
                    proto.streams[old_ch] = _PulseStreamState(
                        direction="playback" if is_pb else "record",
                        old_channel=old_ch,
                        old_stream_idx=old_sidx,
                        create_args=create_raw,
                        corked=summary.get("start_corked"),
                        est_requested_bytes=int(missing_info[0]) if missing_info is not None else 0,
                        requested_bytes_known=(missing_info is not None),
                    )
                    proto.sidx_to_chan[old_sidx] = old_ch
        elif kind == "get_playback_latency":
            old_ch = int(meta)
            st = proto.streams.get(old_ch)
            if st is not None:
                lat = _parse_latency_reply_indices(payload)
                if lat is not None:
                    _woff, w_idx, _roff, r_idx = lat
                    st.last_write_index = w_idx
                    st.last_read_index = r_idx
                    st.pcm_bytes_since_latency = 0

    # ------------------------------------------------------------------
    # Bidirectional Translation (Active After Cold-Boot Reconnect)
    # ------------------------------------------------------------------
    def _process_c2u_translating_locked(self, proto: _PulseChannelProto, data: bytes) -> bytes:
        proto.c2u_buf.extend(data)
        out_parts: List[bytes] = []
        while True:
            frame = _pop_complete_pstream_frame(proto.c2u_buf)
            if frame is None:
                break
            chan, ohi, olo, flags, payload = frame
            # Keep client-space model current for chained suspends/reboots!
            self._record_c2u_frame_locked(proto, chan, payload)
            out_parts.append(self._translate_c2u_frame_locked(proto, chan, ohi, olo, flags, payload))
        return b"".join(out_parts)

    def _process_u2c_translating_locked(self, proto: _PulseChannelProto, data: bytes) -> bytes:
        proto.u2c_buf.extend(data)
        out_parts: List[bytes] = []
        while True:
            frame = _pop_complete_pstream_frame(proto.u2c_buf)
            if frame is None:
                break
            chan, ohi, olo, flags, payload = frame
            translated = self._translate_u2c_frame_locked(proto, chan, ohi, olo, flags, payload)
            out_parts.append(translated)
        return b"".join(out_parts)

    def _translate_c2u_frame_locked(
        self, proto: _PulseChannelProto, chan: int, ohi: int, olo: int, flags: int, payload: bytes
    ) -> bytes:
        if chan != _PA_PSTREAM_CTRL_CHANNEL:
            new_chan = proto.chan_c2s.get(chan, chan)
            # If client uses PA_SEEK_ABSOLUTE (seek_mode == 1 in low 3 bits of flags), adjust
            # the 64-bit byte offset by our write_index bias so it targets the new stream cleanly.
            if (flags & 0x7) == 1 and chan in proto.latency_bias:
                w_bias = proto.latency_bias[chan][0]
                if w_bias > 0:
                    abs_off = ((ohi & 0xFFFFFFFF) << 32) | (olo & 0xFFFFFFFF)
                    adj_off = max(0, abs_off - w_bias)
                    ohi = (adj_off >> 32) & 0xFFFFFFFF
                    olo = adj_off & 0xFFFFFFFF
            return _pack_pstream_frame(new_chan, payload, ohi, olo, flags)

        hdr = _parse_ctrl_header(payload)
        if hdr is None:
            return _pack_pstream_frame(chan, payload, ohi, olo, flags)
        cmd, tag = hdr
        buf = bytearray(payload)

        if cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
            proto.pending_trans[tag] = ("create_playback", None)
        elif cmd == _PA_CMD_CREATE_RECORD_STREAM:
            proto.pending_trans[tag] = ("create_record", None)
        elif cmd == _PA_CMD_FLUSH_PLAYBACK_STREAM:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                st = proto.streams.get(cinfo[0])
                if st is not None:
                    st.pcm_bytes_since_latency = 0
        elif cmd == _PA_CMD_GET_PLAYBACK_LATENCY:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                old_ch = cinfo[0]
                proto.pending_trans[tag] = ("get_playback_latency", old_ch)
                new_ch = proto.chan_c2s.get(old_ch, old_ch)
                struct.pack_into(">I", buf, 11, new_ch & 0xFFFFFFFF)
        elif cmd in _C2S_CHANNEL_FIRST_ARG_CMDS:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                old_ch = cinfo[0]
                new_ch = proto.chan_c2s.get(old_ch, old_ch)
                struct.pack_into(">I", buf, 11, new_ch & 0xFFFFFFFF)
                if cmd in (_PA_CMD_DELETE_PLAYBACK_STREAM, _PA_CMD_DELETE_RECORD_STREAM):
                    proto.chan_c2s.pop(old_ch, None)
                    proto.chan_s2c.pop(new_ch, None)
                    proto.latency_bias.pop(old_ch, None)
        elif cmd in _C2S_SIDX_FIRST_ARG_CMDS:
            sinfo = _read_tag_u32(payload, 10)
            if sinfo is not None:
                old_sidx = sinfo[0]
                new_sidx = proto.sidx_c2s.get(old_sidx, old_sidx)
                struct.pack_into(">I", buf, 11, new_sidx & 0xFFFFFFFF)

        return _pack_pstream_frame(chan, bytes(buf), ohi, olo, flags)

    def _translate_u2c_frame_locked(
        self, proto: _PulseChannelProto, chan: int, ohi: int, olo: int, flags: int, payload: bytes
    ) -> bytes:
        if chan != _PA_PSTREAM_CTRL_CHANNEL:
            old_chan = proto.chan_s2c.get(chan, chan)
            return _pack_pstream_frame(old_chan, payload, ohi, olo, flags)

        hdr = _parse_ctrl_header(payload)
        if hdr is None:
            return _pack_pstream_frame(chan, payload, ohi, olo, flags)
        cmd, tag = hdr
        buf = bytearray(payload)

        if cmd == _PA_CMD_ERROR:
            if tag in proto.private_tags:
                proto.private_tags.discard(tag)
                return b""
            proto.pending_trans.pop(tag, None)
            self._record_u2c_frame_locked(proto, chan, bytes(buf), ohi=ohi, olo=olo, flags=flags)
            return _pack_pstream_frame(chan, bytes(buf), ohi, olo, flags)

        if cmd == _PA_CMD_REPLY:
            if tag in proto.private_tags:
                proto.private_tags.discard(tag)
                return b""
            pend = proto.pending_trans.pop(tag, None)
            if pend is not None:
                kind, meta = pend
                if kind == "get_playback_latency":
                    old_ch = int(meta)
                    bias = proto.latency_bias.get(old_ch)
                    lat = _parse_latency_reply_indices(payload)
                    if lat is not None:
                        w_off, w_idx, r_off, r_idx = lat
                        if bias is not None:
                            w_bias, r_bias = bias
                            w_idx += w_bias
                            r_idx += r_bias
                            struct.pack_into(">q", buf, w_off, w_idx)
                            struct.pack_into(">q", buf, r_off, r_idx)
                        st = proto.streams.get(old_ch)
                        if st is not None:
                            st.last_write_index = w_idx
                            st.last_read_index = r_idx
                            st.pcm_bytes_since_latency = 0
                elif kind in ("create_playback", "create_record"):
                    # Brand-new stream created after cold boot: map identity unless channel collides!
                    cinfo = _read_tag_u32(payload, 10)
                    if cinfo is not None:
                        new_ch, nxt = cinfo
                        sinfo = _read_tag_u32(payload, nxt)
                        if sinfo is not None:
                            new_sidx = sinfo[0]
                            old_ch = new_ch
                            if old_ch in proto.chan_c2s and proto.chan_c2s[old_ch] != new_ch:
                                # Pick free client-side channel id
                                old_ch = max(list(proto.chan_c2s.keys()) + [new_ch]) + 1
                                struct.pack_into(">I", buf, 11, old_ch & 0xFFFFFFFF)
                            proto.chan_c2s[old_ch] = new_ch
                            proto.chan_s2c[new_ch] = old_ch
                            proto.sidx_c2s[new_sidx] = new_sidx
                            proto.sidx_s2c[new_sidx] = new_sidx
            # Also update observer with the client-space translated reply!
            self._record_u2c_frame_locked(proto, chan, bytes(buf), ohi=ohi, olo=olo, flags=flags)
            return _pack_pstream_frame(chan, bytes(buf), ohi, olo, flags)

        if cmd in _S2C_CHANNEL_FIRST_ARG_CMDS:
            cinfo = _read_tag_u32(payload, 10)
            if cinfo is not None:
                new_ch, nxt = cinfo
                old_ch = proto.chan_s2c.get(new_ch, new_ch)
                struct.pack_into(">I", buf, 11, old_ch & 0xFFFFFFFF)
                if cmd == _PA_CMD_REQUEST and not self._paused:
                    ninfo = _read_tag_u32(payload, nxt)
                    if ninfo is not None:
                        st = proto.streams.get(old_ch)
                        if st is not None and st.direction == "playback":
                            st.est_requested_bytes += int(ninfo[0])
        elif cmd == _PA_CMD_SUBSCRIBE_EVENT:
            # SUBSCRIBE_EVENT: L(event_type) L(index)
            einfo = _read_tag_u32(payload, 10)
            if einfo is not None:
                ev_type, nxt = einfo
                iinfo = _read_tag_u32(payload, nxt)
                if iinfo is not None:
                    new_idx = iinfo[0]
                    fac = ev_type & 0x000F
                    if fac == 2 and new_idx in proto.sidx_s2c:  # PA_SUBSCRIPTION_EVENT_SINK_INPUT
                        struct.pack_into(">I", buf, nxt + 1, proto.sidx_s2c[new_idx] & 0xFFFFFFFF)
                    elif fac == 5 and proto.new_client_idx == new_idx and proto.old_client_idx is not None:
                        struct.pack_into(">I", buf, nxt + 1, proto.old_client_idx & 0xFFFFFFFF)

        return _pack_pstream_frame(chan, bytes(buf), ohi, olo, flags)

    def get_audio_telemetry(self) -> Dict[str, Any]:
        """Return lightweight PCM non-zero counters & stream metadata for live diagnostics."""
        with self._lock:
            total = 0
            nonzero = 0
            streams_info: List[Dict[str, Any]] = []
            for cid in sorted(self._protos):
                proto = self._protos[cid]
                total += proto.pcm_frames_total
                nonzero += proto.pcm_frames_nonzero
                for old_ch in sorted(proto.streams):
                    st = proto.streams[old_ch]
                    summary = _parse_create_stream_summary(st.create_args)
                    summary.update(
                        {
                            "cid": cid,
                            "dir": st.direction,
                            "ch": old_ch,
                            "sidx": st.old_stream_idx,
                            "new_sidx": proto.sidx_c2s.get(st.old_stream_idx, st.old_stream_idx),
                            "corked": st.corked,
                            "proxy_corked": old_ch in proto.proxy_corked_streams,
                            "req_b": st.est_requested_bytes if st.requested_bytes_known else None,
                            "mute": st.mute_val,
                            "has_vol": st.volume_args is not None,
                        }
                    )
                    streams_info.append(summary)
            return {"pcm_total": total, "pcm_nonzero": nonzero, "streams": streams_info}

    # ------------------------------------------------------------------
    # State Export (safe to call both pre-dump AND post-dump!)
    # ------------------------------------------------------------------
    def export_state(self, allowed_inodes: Optional[Set[int]] = None) -> Dict[str, Any]:
        """Serialize all active PulseAudio channels & live streams to a JSON-safe dict."""
        with self._lock:
            channels_out: List[Dict[str, Any]] = []
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.upstream_sock is None or ch.client_peer_inode is None:
                    continue
                if allowed_inodes is not None and ch.client_peer_inode not in allowed_inodes:
                    continue
                proto = self._protos.get(cid)
                if proto is None or not proto.auth_done:
                    continue
                streams_out: List[Dict[str, Any]] = []
                for old_ch in sorted(proto.streams):
                    st = proto.streams[old_ch]
                    streams_out.append(
                        {
                            "direction": st.direction,
                            "old_channel": st.old_channel,
                            "old_stream_idx": st.old_stream_idx,
                            "create_args": base64.b64encode(st.create_args).decode("ascii"),
                            "corked": st.corked,
                            "volume_args": (
                                base64.b64encode(st.volume_args).decode("ascii")
                                if st.volume_args is not None
                                else None
                            ),
                            "mute_val": st.mute_val,
                            "last_write_index": st.last_write_index + st.pcm_bytes_since_latency,
                            "last_read_index": st.last_read_index,
                            "est_requested_bytes": st.est_requested_bytes,
                            "requested_bytes_known": st.requested_bytes_known,
                        }
                    )
                inflight_out: List[Dict[str, Any]] = []
                combined_inflight: Dict[int, Tuple[int, bytes]] = {}
                combined_inflight.update(proto.paused_inflight)
                combined_inflight.update(proto.pending_inflight)
                for itag in sorted(combined_inflight):
                    icmd, ipayload = combined_inflight[itag]
                    # Skip stream-creation requests (already handled cleanly if replied; rare mid-create)
                    if icmd in (_PA_CMD_CREATE_PLAYBACK_STREAM, _PA_CMD_CREATE_RECORD_STREAM):
                        continue
                    inflight_out.append(
                        {
                            "tag": int(itag),
                            "cmd": int(icmd),
                            "payload": base64.b64encode(ipayload).decode("ascii"),
                        }
                    )
                buffered_replies_out: List[str] = [
                    base64.b64encode(proto.paused_u2c_replies[rtag]).decode("ascii")
                    for rtag in sorted(proto.paused_u2c_replies)
                    if rtag not in combined_inflight
                ]
                channels_out.append(
                    {
                        "channel_id": cid,
                        "client_peer_inode": int(ch.client_peer_inode),
                        "auth_version_flags": int(proto.auth_version_flags),
                        "set_client_name_args": (
                            base64.b64encode(proto.set_client_name_args).decode("ascii")
                            if proto.set_client_name_args is not None
                            else None
                        ),
                        "old_client_idx": proto.old_client_idx,
                        "subscribe_mask": proto.subscribe_mask,
                        "streams": streams_out,
                        "pending_inflight": inflight_out,
                        "buffered_u2c_replies": buffered_replies_out,
                    }
                )
            return {"version": 1, "channels": channels_out}

    # ------------------------------------------------------------------
    # Cold-Boot Reconnect & Replay (called on fresh boot BEFORE criu restore!)
    # ------------------------------------------------------------------
    def _send_and_await_reply(
        self,
        up: socket.socket,
        cmd: int,
        tag: int,
        args: bytes,
        deferred_events: List[Tuple[int, int, int, int, bytes]],
    ) -> Optional[bytes]:
        payload = _tag_u32(cmd) + _tag_u32(tag) + args
        up.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, payload))
        for _ in range(128):
            ch, ohi, olo, flags, body = _read_one_pstream_frame_blocking(up, timeout=3.0)
            if ch == _PA_PSTREAM_CTRL_CHANNEL:
                hdr = _parse_ctrl_header(body)
                if hdr is not None and hdr[0] in (_PA_CMD_REPLY, _PA_CMD_ERROR) and hdr[1] == tag:
                    return body if hdr[0] == _PA_CMD_REPLY else None
            deferred_events.append((ch, ohi, olo, flags, body))
        return None

    def cold_reconnect_from_state(self, state: Dict[str, Any]) -> Dict[str, int]:
        """Reconnect all saved PulseAudio channels & streams to the new boot's sound server.

        Returns `{"channels": N, "streams": M}`.
        """
        channels_spec: List[Dict[str, Any]] = list(state.get("channels") or [])
        if not channels_spec or not self.upstream_path.exists():
            return {"channels": 0, "streams": 0}

        cookie = _read_pulse_cookie(self._uid)
        reconnected_channels = 0
        reconnected_streams = 0
        max_cid = 0

        for ch_spec in channels_spec:
            old_cid = int(ch_spec["channel_id"])
            peer_ino = int(ch_spec["client_peer_inode"])
            # Clear SHM/MEMFD negotiation bits (0xC0000000) so new boot uses pure inline PCM!
            ver_only = int(ch_spec.get("auth_version_flags") or 35) & 0x0000FFFF
            if ver_only < 16 or ver_only > 35:
                ver_only = 35

            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.settimeout(3.0)
            try:
                up.connect(str(self.upstream_path))
                deferred_events: List[Tuple[int, int, int, int, bytes]] = []
                next_tag = 0x7F000001  # High tag range avoids any collision with client tags!

                # 1. PA_COMMAND_AUTH
                auth_rep = self._send_and_await_reply(
                    up, _PA_CMD_AUTH, next_tag, _tag_u32(ver_only) + _tag_arb(cookie), deferred_events
                )
                next_tag += 1
                if auth_rep is None:
                    raise RuntimeError("PulseAudio cold-boot AUTH rejected")

                proto = _PulseChannelProto(
                    channel_id=old_cid,
                    auth_done=True,
                    auth_version_flags=ver_only,
                    old_client_idx=ch_spec.get("old_client_idx"),
                    subscribe_mask=ch_spec.get("subscribe_mask"),
                    translating=True,
                )

                # 2. PA_COMMAND_SET_CLIENT_NAME
                scn_b64 = ch_spec.get("set_client_name_args")
                if scn_b64:
                    scn_args = base64.b64decode(scn_b64)
                    proto.set_client_name_args = scn_args
                    scn_rep = self._send_and_await_reply(
                        up, _PA_CMD_SET_CLIENT_NAME, next_tag, scn_args, deferred_events
                    )
                    next_tag += 1
                    if scn_rep is not None:
                        ci = _read_tag_u32(scn_rep, 10)
                        if ci is not None:
                            proto.new_client_idx = ci[0]

                # 3. PA_COMMAND_SUBSCRIBE (if previously subscribed)
                if proto.subscribe_mask is not None:
                    self._send_and_await_reply(
                        up, _PA_CMD_SUBSCRIBE, next_tag, _tag_u32(proto.subscribe_mask), deferred_events
                    )
                    next_tag += 1

                # 4. Recreate live playback & record streams
                initial_kicks: List[bytes] = []
                for sspec in ch_spec.get("streams") or []:
                    direction = str(sspec.get("direction") or "playback")
                    old_ch = int(sspec["old_channel"])
                    old_sidx = int(sspec["old_stream_idx"])
                    raw_create = base64.b64decode(str(sspec["create_args"]))
                    # Keep recreated playback streams CORKED during criu restore + THAW so
                    # Boot 2's pipewire-pulse NEVER advances read_index ahead of write_index
                    # before the restored game wakes up! `resume_after_restore()` uncorks them.
                    sanitized_create = _sanitize_create_stream_args(
                        raw_create,
                        reset_device_name=(direction == "playback"),
                        force_start_corked=(direction == "playback"),
                    )
                    cmd_id = _PA_CMD_CREATE_PLAYBACK_STREAM if direction == "playback" else _PA_CMD_CREATE_RECORD_STREAM
                    crep = self._send_and_await_reply(up, cmd_id, next_tag, sanitized_create, deferred_events)
                    next_tag += 1
                    if crep is None:
                        continue
                    cinfo = _read_tag_u32(crep, 10)
                    if cinfo is None:
                        continue
                    new_ch, nxt = cinfo
                    sinfo = _read_tag_u32(crep, nxt)
                    if sinfo is None:
                        continue
                    new_sidx, nxt2 = sinfo
                    missing_info = _read_tag_u32(crep, nxt2) if direction == "playback" else None
                    missing_bytes = missing_info[0] if missing_info is not None else 0

                    proto.chan_c2s[old_ch] = new_ch
                    proto.chan_s2c[new_ch] = old_ch
                    proto.sidx_c2s[old_sidx] = new_sidx
                    proto.sidx_s2c[new_sidx] = old_sidx

                    # Use a SYMMETRIC bias for both write_index and read_index!
                    # Why: guarantees BOTH write_index and read_index are strictly monotonic across
                    # reboots while keeping (write_index - read_index) == exact true buffer fill of
                    # the new stream (preventing stale phantom padding from blocking winepulse!).
                    last_w = int(sspec.get("last_write_index") or 0)
                    last_r = int(sspec.get("last_read_index") or 0)
                    sym_bias = max(last_w, last_r)
                    if sym_bias > 0:
                        proto.latency_bias[old_ch] = (sym_bias, sym_bias)

                    st = _PulseStreamState(
                        direction=direction,
                        old_channel=old_ch,
                        old_stream_idx=old_sidx,
                        create_args=raw_create,
                        corked=sspec.get("corked"),
                        volume_args=(
                            base64.b64decode(sspec["volume_args"])
                            if sspec.get("volume_args")
                            else None
                        ),
                        mute_val=sspec.get("mute_val"),
                        last_write_index=sym_bias,
                        last_read_index=sym_bias,
                        est_requested_bytes=int(sspec.get("est_requested_bytes") or 0),
                        requested_bytes_known=bool(sspec.get("requested_bytes_known", False)),
                    )
                    proto.streams[old_ch] = st
                    proto.sidx_to_chan[old_sidx] = old_ch

                    # For playback streams: keep corked during criu restore (we passed
                    # `force_start_corked=True` above) and defer uncorking to `resume_after_restore()`
                    # so pipewire-pulse never runs dry while the game is still restoring!
                    # For record streams: replay cork state directly.
                    if direction == "playback":
                        if _parse_create_stream_summary(sanitized_create).get("start_corked") is not True:
                            self._send_and_await_reply(
                                up,
                                _PA_CMD_CORK_PLAYBACK_STREAM,
                                next_tag,
                                _tag_u32(new_ch) + _tag_bool(True),
                                deferred_events,
                            )
                            next_tag += 1
                        if not st.corked:
                            proto.proxy_corked_streams.add(old_ch)
                    elif st.corked is not None:
                        self._send_and_await_reply(
                            up,
                            _PA_CMD_CORK_RECORD_STREAM,
                            next_tag,
                            _tag_u32(new_ch) + _tag_bool(bool(st.corked)),
                            deferred_events,
                        )
                        next_tag += 1

                    # Replay volume / mute for playback sink inputs
                    if direction == "playback" and st.volume_args is not None:
                        self._send_and_await_reply(
                            up,
                            _PA_CMD_SET_SINK_INPUT_VOLUME,
                            next_tag,
                            _tag_u32(new_sidx) + st.volume_args,
                            deferred_events,
                        )
                        next_tag += 1
                    if direction == "playback" and st.mute_val is not None:
                        self._send_and_await_reply(
                            up,
                            _PA_CMD_SET_SINK_INPUT_MUTE,
                            next_tag,
                            _tag_u32(new_sidx) + _tag_bool(bool(st.mute_val)),
                            deferred_events,
                        )
                        next_tag += 1

                    # Queue an immediate PA_COMMAND_REQUEST so libpulse/winepulse wakes up with
                    # positive `s->requested_bytes` headroom as soon as the restored process unpauses!
                    if direction == "playback" and not st.corked:
                        target_headroom = min(max(int(missing_bytes or 16384), 16384), 65536)
                        if st.requested_bytes_known:
                            kick_nbytes = max(0, target_headroom - st.est_requested_bytes)
                        else:
                            kick_nbytes = target_headroom if missing_bytes > 0 else 16384
                        if kick_nbytes > 0:
                            kick_payload = (
                                _tag_u32(_PA_CMD_REQUEST)
                                + _tag_u32(_PA_INVALID_INDEX)
                                + _tag_u32(old_ch)
                                + _tag_u32(kick_nbytes)
                            )
                            initial_kicks.append(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, kick_payload))
                            st.est_requested_bytes += kick_nbytes
                            st.requested_bytes_known = True

                    reconnected_streams += 1

                # 5. Re-issue any in-flight client control requests that were awaiting a server
                #    REPLY when criu dump froze the process (e.g. GET_PLAYBACK_LATENCY). Preserves
                #    the client's exact original tag so libpulse/winepulse unblocks immediately!
                inflight_replies: List[bytes] = []
                for ispec in ch_spec.get("pending_inflight") or []:
                    try:
                        itag = int(ispec["tag"])
                        ipayload = base64.b64decode(str(ispec["payload"]))
                    except (KeyError, ValueError, TypeError):
                        continue
                    try:
                        t_req = self._translate_c2u_frame_locked(
                            proto, _PA_PSTREAM_CTRL_CHANNEL, 0, 0, 0, ipayload
                        )
                        up.sendall(t_req)
                        # Wait synchronously for the matching reply on this tag so it is buffered
                        # immediately for delivery on resume (before any post-restore requests)!
                        for _ in range(64):
                            rch, rohi, rolo, rflags, rbody = _read_one_pstream_frame_blocking(up, timeout=2.0)
                            if rch == _PA_PSTREAM_CTRL_CHANNEL:
                                rhdr = _parse_ctrl_header(rbody)
                                if rhdr is not None and rhdr[0] in (_PA_CMD_REPLY, _PA_CMD_ERROR) and rhdr[1] == itag:
                                    inflight_replies.append(
                                        self._translate_u2c_frame_locked(proto, rch, rohi, rolo, rflags, rbody)
                                    )
                                    break
                            deferred_events.append((rch, rohi, rolo, rflags, rbody))
                    except OSError:
                        break

                up.setblocking(False)
                ch_obj = _ProxyChannel(
                    channel_id=old_cid,
                    client_sock=None,
                    upstream_sock=up,
                    client_peer_inode=peer_ino,
                )
                # Translate any events that arrived during replay and buffer them for delivery on resume
                for ev_ch, ev_ohi, ev_olo, ev_flags, ev_body in deferred_events:
                    t_frame = self._translate_u2c_frame_locked(proto, ev_ch, ev_ohi, ev_olo, ev_flags, ev_body)
                    if t_frame:
                        ch_obj.buffered_from_upstream.append((t_frame, []))
                for br_b64 in ch_spec.get("buffered_u2c_replies") or []:
                    try:
                        ch_obj.buffered_from_upstream.append((base64.b64decode(str(br_b64)), []))
                    except (ValueError, TypeError):
                        pass
                for rframe in inflight_replies:
                    ch_obj.buffered_from_upstream.append((rframe, []))
                for kframe in initial_kicks:
                    ch_obj.buffered_from_upstream.append((kframe, []))

                proto.paused_inflight.clear()
                proto.paused_u2c_replies.clear()
                with self._lock:
                    self._channels[old_cid] = ch_obj
                    self._protos[old_cid] = proto
                    max_cid = max(max_cid, old_cid)
                reconnected_channels += 1
            except Exception:
                try:
                    up.close()
                except OSError:
                    pass
                continue

        with self._lock:
            if max_cid > 0:
                self._next_channel_id = max(self._next_channel_id, max_cid + 1)
                self._paused = True
                self._connected_event.set()
        self._wake()
        return {"channels": reconnected_channels, "streams": reconnected_streams}
