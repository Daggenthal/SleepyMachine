"""Stateful X11 wire-protocol observer, serializer & cold-boot reconnecting proxy.

Allows CRIU-checkpointed X11 / Proton / Wine games to survive a FULL system reboot
or shutdown + power-on (when the host Xwayland / Gamescope X11 server has restarted
from scratch with new client resource ID bases, atoms, and sequence numbers).

How it works:
  1. Same-boot operation (`translating=False`):
     - Zero-modification passthrough (raw bytes + SCM_RIGHTS fds forwarded verbatim).
     - Non-invasively parses 4-byte X11 packet boundaries on a shadow buffer to track:
       * Setup handshake (`resource_id_base`, `resource_id_mask`, `root`, `colormap`, `visual`)
       * Exact `client_seq` request counter (including BIG-REQUESTS)
       * `QueryExtension` opcodes/events/errors + extension `QueryVersion` handshakes
       * `InternAtom` table (`old_atom_id <-> name`)
       * Live X11 resources: Windows (geometry, attributes, properties such as `STEAM_GAME`,
         mapped state, XI2/RandR event masks), Pixmaps, GCs, Colormaps, Cursors.
  2. Cold-boot reconnect (`cold_reconnect_from_state()`):
     - Opens fresh upstream connections to the new boot's X11 / Gamescope Xwayland server
       using the new boot's `XAUTHORITY` cookie.
     - Builds a bundle-wide O(1) cross-channel XID translator (`old_base_i <-> new_base_i`
       plus `root`/`colormap`/`visual` remapping) and Atom translator (`old_atom <-> new_atom`).
     - Replays extensions, version negotiations, atoms, colormaps, windows (parent-before-child,
       preserving `STEAM_GAME` & WM properties and XI2/RandR input masks), pixmaps, GCs, cursors.
     - Computes exact `seq_delta = (saved_client_seq - replay_req_count) & 0xFFFF` per channel
       and activates bidirectional wire translation (`translating=True`) for those reconnected
       channels so Wine / `libxcb` / `libX11` see unbroken sequence numbers and resource IDs.
     - Exports `window_remap: {old_wid: new_wid}` so `VK_LAYER_STEAM_QUICK_RESUME` creates
       its private `xcb_connection_t` swapchain directly against the new real X11 Window ID
       at 100% native DRI3/Present speed (zero proxy translation on Vulkan frame presents!).
"""

from __future__ import annotations

import base64
import errno
import os
import socket
import struct
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple

from .wayland_proxy import UnixStreamProxy, _ProxyChannel, _close_fds, _recv_with_fds


def _pad4(n: int) -> int:
    return (n + 3) & ~3


def _read_xauth_cookie(xauth_path: Optional[Path], display_num: str) -> Tuple[bytes, bytes]:
    """Return `(auth_name, auth_data)` from an Xauthority file for `display_num`, or `(b'', b'')`."""
    if xauth_path is None or not xauth_path.is_file():
        return (b"", b"")
    try:
        raw = xauth_path.read_bytes()
    except OSError:
        return (b"", b"")

    target_num = display_num.encode("ascii", errors="ignore")
    fallback: Tuple[bytes, bytes] = (b"", b"")
    off = 0
    n = len(raw)
    while off + 2 <= n:
        _family = struct.unpack_from(">H", raw, off)[0]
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
        _addr, num, name, data = fields
        if name == b"MIT-MAGIC-COOKIE-1" and data:
            if num == target_num or num == b"":
                return (name, data)
            if not fallback[0]:
                fallback = (name, data)
    return fallback


def _recv_exact_blocking(sock: socket.socket, n: int, timeout: float = 3.0) -> bytes:
    sock.settimeout(timeout)
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"EOF while reading {n} bytes from X11 server (got {len(buf)})")
        buf.extend(chunk)
    return bytes(buf)


def _send_all_blocking(sock: socket.socket, data: bytes, timeout: float = 3.0) -> None:
    sock.settimeout(timeout)
    sock.sendall(data)


def _perform_x11_setup(
    sock: socket.socket,
    byte_order: str,
    auth_name: bytes,
    auth_data: bytes,
    timeout: float = 3.0,
) -> Dict[str, int]:
    """Perform an X11 connection setup handshake and return parsed server parameters."""
    bo = "<" if byte_order == "l" else ">"
    bo_byte = b"l" if byte_order == "l" else b"B"
    hdr = struct.pack(
        f"{bo}BBHHHH2x",
        bo_byte[0],
        0,
        11,
        0,
        len(auth_name),
        len(auth_data),
    )
    pad_name = b"\x00" * (_pad4(len(auth_name)) - len(auth_name))
    pad_data = b"\x00" * (_pad4(len(auth_data)) - len(auth_data))
    _send_all_blocking(sock, hdr + auth_name + pad_name + auth_data + pad_data, timeout=timeout)

    rep_hdr = _recv_exact_blocking(sock, 8, timeout=timeout)
    status = rep_hdr[0]
    add_words = struct.unpack_from(f"{bo}H", rep_hdr, 6)[0]
    body = _recv_exact_blocking(sock, add_words * 4, timeout=timeout)
    if status != 1:
        reason_len = rep_hdr[1]
        reason = body[:reason_len].decode("latin1", errors="replace")
        raise RuntimeError(f"X11 setup handshake rejected (status={status}): {reason}")

    return _parse_setup_success(bo, rep_hdr + body)


def _parse_setup_success(bo: str, pkt: bytes) -> Dict[str, int]:
    """Parse X11 SetupSuccess response packet into core IDs."""
    if len(pkt) < 40:
        return {}
    res_base, res_mask = struct.unpack_from(f"{bo}II", pkt, 12)
    vendor_len = struct.unpack_from(f"{bo}H", pkt, 24)[0]
    num_roots = pkt[28]
    num_formats = pkt[29]
    screen_off = 40 + _pad4(vendor_len) + (num_formats * 8)
    root_win = 0
    default_cmap = 0
    root_visual = 0
    width_px = 0
    height_px = 0
    if num_roots >= 1 and screen_off + 36 <= len(pkt):
        root_win, default_cmap = struct.unpack_from(f"{bo}II", pkt, screen_off)
        width_px, height_px = struct.unpack_from(f"{bo}HH", pkt, screen_off + 20)
        root_visual = struct.unpack_from(f"{bo}I", pkt, screen_off + 32)[0]
    return {
        "resource_id_base": int(res_base),
        "resource_id_mask": int(res_mask),
        "root_window": int(root_win),
        "default_colormap": int(default_cmap),
        "root_visual": int(root_visual),
        "screen_width": int(width_px),
        "screen_height": int(height_px),
    }


def _read_one_x11_server_msg(sock: socket.socket, bo: str, timeout: float = 3.0) -> bytes:
    """Read one framed X11 server->client message (Error, Reply, Event, or GenericEvent)."""
    hdr = _recv_exact_blocking(sock, 32, timeout=timeout)
    mtype = hdr[0]
    if mtype == 1 or mtype == 35:  # Reply or GenericEvent
        extra_words = struct.unpack_from(f"{bo}I", hdr, 4)[0]
        if extra_words > 0:
            return hdr + _recv_exact_blocking(sock, extra_words * 4, timeout=timeout)
    return hdr


def _pop_complete_client_request(buf: bytearray, bo: str) -> Optional[bytes]:
    """Pop one complete X11 client->server request from `buf`, or return None if incomplete."""
    if len(buf) < 4:
        return None
    req_words = struct.unpack_from(f"{bo}H", buf, 2)[0]
    if req_words == 0:
        # BIG-REQUESTS extended length (32-bit word count at bytes 4..8)
        if len(buf) < 8:
            return None
        big_words = struct.unpack_from(f"{bo}I", buf, 4)[0]
        total = big_words * 4
    else:
        total = req_words * 4
    if total < 4 or len(buf) < total:
        return None
    pkt = bytes(buf[:total])
    del buf[:total]
    return pkt


def _pop_complete_server_msg(buf: bytearray, bo: str) -> Optional[bytes]:
    """Pop one complete X11 server->client message from `buf`, or return None if incomplete."""
    if len(buf) < 32:
        return None
    mtype = buf[0] & 0x7F
    if mtype == 1 or mtype == 35:  # Reply or GenericEvent
        extra_words = struct.unpack_from(f"{bo}I", buf, 4)[0]
        total = 32 + extra_words * 4
    else:
        total = 32
    if len(buf) < total:
        return None
    pkt = bytes(buf[:total])
    del buf[:total]
    return pkt


def _req_header_len(pkt: bytes, bo: str) -> int:
    """Return byte offset where standard request body begins (4 for normal, 8 for BIG-REQUESTS)."""
    if len(pkt) >= 8 and struct.unpack_from(f"{bo}H", pkt, 2)[0] == 0:
        return 8
    return 4


def _parse_value_list(pkt: bytes, bo: str, mask: int, values_off: int, max_bit: int = 31) -> Dict[int, int]:
    """Parse X11 bitmask value-list (`u32` per set bit) into `{bit_index: value}`."""
    vals: Dict[int, int] = {}
    off = values_off
    for bit in range(max_bit + 1):
        if mask & (1 << bit):
            if off + 4 > len(pkt):
                break
            vals[bit] = struct.unpack_from(f"{bo}I", pkt, off)[0]
            off += 4
    return vals


def _pack_value_list(bo: str, vals: Dict[int, int]) -> Tuple[int, bytes]:
    mask = 0
    parts: List[bytes] = []
    for bit in sorted(vals.keys()):
        mask |= (1 << bit)
        parts.append(struct.pack(f"{bo}I", int(vals[bit]) & 0xFFFFFFFF))
    return mask, b"".join(parts)


# Predefined X11 Atoms (1..68) never change across X servers
_ATOM_ATOM = 4
_ATOM_WINDOW = 33

# Window attribute bit indices whose values are XIDs
# bit 0: background-pixmap, bit 2: border-pixmap, bit 13: colormap, bit 14: cursor
_WIN_ATTR_XID_BITS = {0, 2, 13, 14}
# GC attribute bit indices whose values are XIDs
# bit 10: tile, bit 11: stipple, bit 14: font, bit 19: clip-mask
_GC_ATTR_XID_BITS = {10, 11, 14, 19}

# Extension version-negotiation sub-opcodes to record and replay on cold reconnect
_EXT_VERSION_SUBOPS: Dict[str, Set[int]] = {
    "BIG-REQUESTS": {0},          # BigReqEnable
    "Generic Event Extension": {0},  # GEQueryVersion
    "XInputExtension": {47},      # XIQueryVersion
    "RANDR": {0},                 # RRQueryVersion
    "XFIXES": {0},                # XFixesQueryVersion
    "SHAPE": {0},                 # ShapeQueryVersion
    "SYNC": {0},                  # SyncInitialize
    "XKEYBOARD": {0},             # XkbUseExtension
    "MIT-SHM": {0},               # ShmQueryVersion
    "Composite": {0},             # CompositeQueryVersion
    "DAMAGE": {0},                # DamageQueryVersion
    "Present": {0},               # PresentQueryVersion
    "DRI3": {0},                  # DRI3QueryVersion
}

# Core X11 opcodes whose first 4-byte field (after header) is a single XID
_CORE_OP_SINGLE_XID_AT_4 = {
    3, 4, 5, 6, 8, 9, 10, 11, 13, 14, 15, 21, 38, 39, 42, 45, 46, 47,
    54, 58, 59, 60, 61, 79, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 95, 96, 97,
}
# Core X11 opcodes with two XIDs at +4 and +8
_CORE_OP_TWO_XIDS_AT_4_8 = {7, 40, 41, 53, 57, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 80}
# Core X11 opcodes with three XIDs at +4, +8, +12
_CORE_OP_THREE_XIDS_AT_4_8_12 = {62, 63, 78, 93, 94}


@dataclass
class _X11WindowState:
    wid: int
    owner_channel_id: int
    parent: int
    depth: int
    x: int
    y: int
    width: int
    height: int
    border_width: int
    wclass: int
    visual: int
    attrs: Dict[int, int] = field(default_factory=dict)
    mapped: bool = False
    # prop_atom -> (type_atom, fmt, raw_bytes)
    properties: Dict[int, Tuple[int, int, bytes]] = field(default_factory=dict)
    # List of (owner_channel_id, raw_masks_payload) for XISelectEvents
    xi_event_masks: List[Tuple[int, bytes]] = field(default_factory=list)
    # RandR SelectInput mask per channel: channel_id -> enable_mask
    rr_masks: Dict[int, int] = field(default_factory=dict)
    created_order: int = 0


@dataclass
class _X11ChannelProto:
    channel_id: int
    byte_order: str = "l"  # 'l' (little endian) or 'B' (big endian)
    client_setup_done: bool = False
    server_setup_done: bool = False
    client_setup_buf: bytearray = field(default_factory=bytearray)
    server_setup_buf: bytearray = field(default_factory=bytearray)
    c2u_buf: bytearray = field(default_factory=bytearray)
    u2c_buf: bytearray = field(default_factory=bytearray)

    # Client-facing (original boot) parameters
    old_resource_base: int = 0
    old_resource_mask: int = 0x001FFFFF
    old_root_window: int = 0
    old_default_colormap: int = 0
    old_root_visual: int = 0
    client_seq: int = 0
    big_requests_enabled: bool = False

    # name -> (old_major, old_first_event, old_first_error)
    extensions: Dict[str, Tuple[int, int, int]] = field(default_factory=dict)
    # old_major -> name
    major_to_ext: Dict[int, str] = field(default_factory=dict)
    # (ext_name, raw_request_bytes_with_subop)
    ext_version_reqs: List[Tuple[str, bytes]] = field(default_factory=list)
    # Root-window subscriptions (Wine winex11.drv & SDL2 select XI_RawMotion / RRSelectInput /
    # CWEventMask directly on DefaultRootWindow, which is NOT in self._windows!)
    root_xi_event_masks: Optional[bytes] = None
    root_rr_mask: Optional[int] = None
    root_event_mask: Optional[int] = None

    # Pending requests on original boot (by client_seq & 0xFFFF)
    pending_obs: Dict[int, Tuple[str, Any]] = field(default_factory=dict)

    # Active cold-boot translation state (only used when translating=True)
    translating: bool = False
    new_resource_base: int = 0
    new_resource_mask: int = 0x001FFFFF
    new_root_window: int = 0
    new_default_colormap: int = 0
    new_root_visual: int = 0
    seq_delta: int = 0  # (client_seq - server_seq) & 0xFFFF
    server_seq: int = 0

    # Extension translation maps (only populated when translating=True)
    ext_major_c2s: Dict[int, int] = field(default_factory=dict)
    ext_major_s2c: Dict[int, int] = field(default_factory=dict)
    ext_event_s2c: Dict[int, int] = field(default_factory=dict)
    ext_error_s2c: Dict[int, int] = field(default_factory=dict)
    # Pending requests during translation (by server_seq & 0xFFFF -> (tag, meta))
    pending_trans: Dict[int, Tuple[str, Any]] = field(default_factory=dict)
    # Sequence numbers of QueryExtension("MIT-SHM") replies that must be masked as present=0
    # in non-translating observation mode (prevents cross-IPC-namespace SysV SHM collisions).
    pending_hide_ext_seqs: Set[int] = field(default_factory=set)
    u2c_patching: bool = False
    u2c_already_sent: int = 0
    # Replies/Errors that arrived AFTER pause_for_checkpoint() while buffered in
    # `ch.buffered_from_upstream` (never delivered to the frozen game before `criu dump`).
    # Stored in client-space wire format; cleared on `resume_after_restore()`.
    paused_u2c_replies: List[bytes] = field(default_factory=list)


class X11ProtocolProxy(UnixStreamProxy):
    """Stateful X11 proxy supporting zero-overhead same-boot passthrough AND full cold-boot reconnect."""

    def __init__(
        self,
        upstream_path: Path,
        listen_path: Path,
        name: str = "X11Proxy",
        hide_mit_shm: Optional[bool] = None,
        on_window_event: Optional[Callable[[int], None]] = None,
    ) -> None:
        super().__init__(upstream_path=upstream_path, listen_path=listen_path, name=name)
        self.hide_mit_shm: bool = (
            (os.environ.get("SQR_KEEP_MIT_SHM") != "1") if hide_mit_shm is None else bool(hide_mit_shm)
        )
        self._on_window_event: Optional[Callable[[int], None]] = on_window_event
        self._pending_window_events: List[int] = []
        self._protos: Dict[int, _X11ChannelProto] = {}

        # Global resource tables (all keys/values stored in client-facing / original-boot ID space!)
        self._next_create_order: int = 1
        self._atoms_by_id: Dict[int, str] = {}
        self._atoms_by_name: Dict[str, int] = {}
        self._windows: Dict[int, _X11WindowState] = {}
        self._pixmaps: Dict[int, Tuple[int, int, int, int, int]] = {}  # pid -> (cid, depth, drawable, w, h)
        self._gcs: Dict[int, Tuple[int, int, Dict[int, int]]] = {}     # gcid -> (cid, drawable, vals)
        self._colormaps: Dict[int, Tuple[int, int, int, int]] = {}     # cmid -> (cid, alloc, wid, visual)
        self._cursors: Dict[int, Tuple[int, int, bytes]] = {}          # curid -> (cid, opcode, raw_pkt)
        # Client-space cursor XIDs guaranteed to exist on the current upstream X11 server after
        # cold-boot reconnect (replayed core CreateCursor + any cursor created post-reconnect).
        # Any un-recreated Boot-1 cursor (e.g. RENDER CreateCursor / CreateGlyphCursor from
        # Wine `winex11.so` + `libXcursor`) is safely translated to None (0) or NoOperation so
        # Boot-2 Xwayland never aborts the game with `BadCursor`!
        self._recreated_cursors: Set[int] = set()

        # Global cross-channel cold-boot translation tables
        self._xid_base_c2s: Dict[int, int] = {}  # old_base -> new_base
        self._xid_base_s2c: Dict[int, int] = {}  # new_base -> old_base
        self._xid_mask: int = 0x001FFFFF
        self._special_xid_c2s: Dict[int, int] = {}  # old_root/cmap/visual -> new
        self._special_xid_s2c: Dict[int, int] = {}  # new_root/cmap/visual -> old
        self._atom_c2s: Dict[int, int] = {}         # old_atom -> new_atom
        self._atom_s2c: Dict[int, int] = {}         # new_atom -> old_atom
        self._window_remap: Dict[int, int] = {}     # old_wid -> new_wid (for vk_layer & show_windows)
        # Monotonic X11 Server Time (CARD32 ms) continuity across reboots:
        # Wine's winex11.so stores `focus_time_prop` from Boot 1's Xwayland clock and rejects
        # WM_TAKE_FOCUS whenever `saved_focus_time >= new_timestamp` (unsigned)! Conversely,
        # Boot 2's Xwayland rejects XSetInputFocus / GrabPointer when client sends Boot 1's
        # higher timestamp. Shifting server Time forward by `_time_offset` keeps both sides synced.
        self._last_server_time: int = 0
        self._time_offset: int = 0
        self._reconnect_server_time: int = 0
        self._reconnect_mono: float = 0.0

    # ------------------------------------------------------------------
    # XID & Atom Translation Helpers
    # ------------------------------------------------------------------
    def map_xid_c2s(self, xid: int) -> int:
        if xid <= 1:
            return xid
        sp = self._special_xid_c2s.get(xid)
        if sp is not None:
            return sp
        mask = self._xid_mask
        base = xid & ~mask
        new_base = self._xid_base_c2s.get(base)
        if new_base is not None:
            return new_base | (xid & mask)
        return xid

    def map_xid_s2c(self, xid: int) -> int:
        if xid <= 1:
            return xid
        sp = self._special_xid_s2c.get(xid)
        if sp is not None:
            return sp
        mask = self._xid_mask
        base = xid & ~mask
        old_base = self._xid_base_s2c.get(base)
        if old_base is not None:
            return old_base | (xid & mask)
        return xid

    def map_cursor_c2s(self, xid: int) -> int:
        """Translate a client-space Cursor XID for Boot 2, falling back to None (0) if un-recreated."""
        if xid == 0:
            return 0
        if xid not in self._recreated_cursors:
            return 0
        return self.map_xid_c2s(xid)

    def map_atom_c2s(self, atom: int) -> int:
        if atom <= 68:
            return atom
        return self._atom_c2s.get(atom, atom)

    def map_atom_s2c(self, atom: int) -> int:
        if atom <= 68:
            return atom
        return self._atom_s2c.get(atom, atom)

    def _note_client_space_time(self, t: int) -> None:
        t32 = int(t) & 0xFFFFFFFF
        if t32 == 0:
            return
        if self._last_server_time == 0 or ((t32 - self._last_server_time) & 0xFFFFFFFF) < 0x80000000:
            self._last_server_time = t32

    def map_time_s2c(self, t: int) -> int:
        t32 = int(t) & 0xFFFFFFFF
        if t32 == 0 or self._time_offset == 0:
            return t32
        out = (t32 + self._time_offset) & 0xFFFFFFFF
        return 1 if out == 0 else out

    def map_time_c2s(self, t: int, clamp_future_to_current: bool = False) -> int:
        t32 = int(t) & 0xFFFFFFFF
        if t32 == 0 or self._time_offset == 0:
            return t32
        out = (t32 - self._time_offset) & 0xFFFFFFFF
        if out == 0:
            out = 1
        if clamp_future_to_current and self._reconnect_server_time > 0:
            elapsed_ms = max(0, int((time.monotonic() - self._reconnect_mono) * 1000.0))
            est_now = (self._reconnect_server_time + elapsed_ms) & 0xFFFFFFFF
            ahead = (out - est_now) & 0xFFFFFFFF
            if 0 < ahead < 0x80000000:
                return 0  # CurrentTime — prevents Xwayland silently rejecting future timestamps
        return out

    def resume_after_restore(self) -> None:
        with self._lock:
            for proto in self._protos.values():
                proto.paused_u2c_replies.clear()
        super().resume_after_restore()

    def set_window_callback(self, callback: Optional[Callable[[int], None]]) -> None:
        """Register a non-blocking callback invoked with upstream window IDs on top-level Create/Map."""
        with self._lock:
            self._on_window_event = callback

    def get_window_remap(self) -> Dict[int, int]:
        with self._lock:
            return dict(self._window_remap)

    def get_mapped_top_level_windows(self) -> List[int]:
        """Return new-boot window IDs of all mapped visible top-level windows (sorted largest first)."""
        with self._lock:
            root_ids = {p.old_root_window for p in self._protos.values() if p.old_root_window}
            cands: List[Tuple[int, int]] = []
            for wid, wst in self._windows.items():
                if not wst.mapped or wst.wclass == 2:  # skip unmapped & InputOnly
                    continue
                if wst.width <= 1 and wst.height <= 1:
                    continue
                if root_ids and wst.parent not in root_ids:
                    continue
                new_wid = self._window_remap.get(wid, wid)
                cands.append((wst.width * wst.height, new_wid))
            cands.sort(reverse=True)
            seen: Set[int] = set()
            out: List[int] = []
            for _area, nw in cands:
                if nw > 0 and nw not in seen:
                    seen.add(nw)
                    out.append(nw)
            return out

    # ------------------------------------------------------------------
    # Override UnixStreamProxy I/O hooks
    # ------------------------------------------------------------------
    def _ensure_proto_locked(self, cid: int) -> _X11ChannelProto:
        proto = self._protos.get(cid)
        if proto is None:
            proto = _X11ChannelProto(channel_id=cid)
            self._protos[cid] = proto
        return proto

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
                        self._cleanup_channel_resources_locked(cid)
            return

        pending_wids: List[int] = []
        win_cb: Optional[Callable[[int], None]] = None
        with self._lock:
            ch = self._channels.get(cid)
            if ch is None or ch.upstream_sock is None:
                _close_fds(fds)
                return
            proto = self._ensure_proto_locked(cid)
            if proto.translating:
                try:
                    out_data = self._process_c2u_translating_locked(proto, data)
                except Exception:
                    proto.c2u_buf.clear()
                    out_data = data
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
            if self._pending_window_events:
                pending_wids = self._pending_window_events
                self._pending_window_events = []
                win_cb = self._on_window_event

        if win_cb is not None and pending_wids:
            for wid in pending_wids:
                try:
                    win_cb(wid)
                except Exception:
                    pass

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
                    self._cleanup_channel_resources_locked(cid)
            return

        with self._lock:
            ch = self._channels.get(cid)
            if ch is None:
                _close_fds(fds)
                return
            proto = self._ensure_proto_locked(cid)
            if proto.translating:
                try:
                    out_data = self._process_u2c_translating_locked(proto, data)
                except Exception:
                    proto.u2c_buf.clear()
                    out_data = data
                if out_data or fds:
                    ch.buffered_from_upstream.append((out_data, fds))
                    if not self._paused and not paused:
                        self._flush_u2c_locked(ch)
            else:
                try:
                    out_data = self._observe_u2c_locked(proto, data)
                except Exception:
                    proto.u2c_buf.clear()
                    proto.u2c_patching = False
                    proto.u2c_already_sent = 0
                    proto.pending_hide_ext_seqs.clear()
                    out_data = data
                if out_data or fds:
                    ch.buffered_from_upstream.append((out_data, fds))
                    if not self._paused and not paused:
                        self._flush_u2c_locked(ch)

    def _drain_client_to_upstream_locked(self, ch: _ProxyChannel) -> None:
        cli = ch.client_sock
        if cli is None or ch.upstream_sock is None:
            return
        proto = self._ensure_proto_locked(ch.channel_id)
        while True:
            try:
                data, fds = _recv_with_fds(cli)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                break
            if not data and not fds:
                break
            if proto.translating:
                try:
                    out_data = self._process_c2u_translating_locked(proto, data)
                except Exception:
                    proto.c2u_buf.clear()
                    out_data = data
                if out_data or fds:
                    ch.buffered_from_client.append((out_data, fds))
            else:
                try:
                    self._observe_c2u_locked(proto, data)
                except Exception:
                    proto.c2u_buf.clear()
                ch.buffered_from_client.append((data, fds))
        self._flush_c2u_locked(ch)

    def _cleanup_channel_resources_locked(self, cid: int) -> None:
        self._protos.pop(cid, None)
        for wid in [w for w, st in self._windows.items() if st.owner_channel_id == cid]:
            self._windows.pop(wid, None)
        for pid in [p for p, v in self._pixmaps.items() if v[0] == cid]:
            self._pixmaps.pop(pid, None)
        for gcid in [g for g, v in self._gcs.items() if v[0] == cid]:
            self._gcs.pop(gcid, None)
        for cmid in [c for c, v in self._colormaps.items() if v[0] == cid]:
            self._colormaps.pop(cmid, None)
        for curid in [c for c, v in self._cursors.items() if v[0] == cid]:
            self._cursors.pop(curid, None)
            self._recreated_cursors.discard(curid)

    # ------------------------------------------------------------------
    # Observation (Same-Boot Zero-Modification Tap)
    # ------------------------------------------------------------------
    def _observe_c2u_locked(self, proto: _X11ChannelProto, data: bytes) -> None:
        if not data:
            return
        if not proto.client_setup_done:
            proto.client_setup_buf.extend(data)
            if len(proto.client_setup_buf) < 12:
                return
            proto.byte_order = "B" if proto.client_setup_buf[0] == ord("B") else "l"
            bo = "<" if proto.byte_order == "l" else ">"
            auth_name_len, auth_data_len = struct.unpack_from(f"{bo}HH", proto.client_setup_buf, 6)
            setup_len = 12 + _pad4(auth_name_len) + _pad4(auth_data_len)
            if len(proto.client_setup_buf) < setup_len:
                return
            rem = bytes(proto.client_setup_buf[setup_len:])
            proto.client_setup_buf.clear()
            proto.client_setup_done = True
            if rem:
                proto.c2u_buf.extend(rem)
        else:
            proto.c2u_buf.extend(data)

        bo = "<" if proto.byte_order == "l" else ">"
        while True:
            pkt = _pop_complete_client_request(proto.c2u_buf, bo)
            if pkt is None:
                break
            proto.client_seq = (proto.client_seq + 1) & 0xFFFFFFFF
            self._record_client_request_locked(proto, pkt, bo)

    def _observe_u2c_locked(self, proto: _X11ChannelProto, data: bytes) -> bytes:
        if not data:
            return b""
        bo = "<" if proto.byte_order == "l" else ">"
        if not proto.server_setup_done:
            proto.server_setup_buf.extend(data)
            if len(proto.server_setup_buf) < 8:
                return data
            add_words = struct.unpack_from(f"{bo}H", proto.server_setup_buf, 6)[0]
            setup_len = 8 + add_words * 4
            if len(proto.server_setup_buf) < setup_len:
                return data
            setup_pkt = bytes(proto.server_setup_buf[:setup_len])
            rem = bytes(proto.server_setup_buf[setup_len:])
            proto.server_setup_buf.clear()
            proto.server_setup_done = True
            if setup_pkt[0] == 1:
                info = _parse_setup_success(bo, setup_pkt)
                proto.old_resource_base = info.get("resource_id_base", 0)
                proto.old_resource_mask = info.get("resource_id_mask", 0x001FFFFF)
                proto.old_root_window = info.get("root_window", 0)
                proto.old_default_colormap = info.get("default_colormap", 0)
                proto.old_root_visual = info.get("root_visual", 0)
                if proto.old_resource_mask:
                    self._xid_mask = proto.old_resource_mask
            if rem:
                proto.u2c_buf.extend(rem)
            while True:
                msg = _pop_complete_server_msg(proto.u2c_buf, bo)
                if msg is None:
                    break
                self._record_server_msg_locked(proto, msg, bo)
            return data

        if not proto.u2c_patching and not proto.pending_hide_ext_seqs:
            proto.u2c_buf.extend(data)
            while True:
                msg = _pop_complete_server_msg(proto.u2c_buf, bo)
                if msg is None:
                    break
                self._record_server_msg_locked(proto, msg, bo)
            return data

        # Patch mode: selectively mask QueryExtension("MIT-SHM") reply as present=0 while
        # preserving exact byte framing even across split/coalesced Unix socket reads.
        if not proto.u2c_patching:
            proto.u2c_patching = True
            proto.u2c_already_sent = len(proto.u2c_buf)
        proto.u2c_buf.extend(data)
        out_parts: List[bytes] = []
        while True:
            msg = _pop_complete_server_msg(proto.u2c_buf, bo)
            if msg is None:
                break
            msg_out = msg
            if msg[0] == 1 and len(msg) >= 12:
                seq16 = struct.unpack_from(f"{bo}H", msg, 2)[0]
                if seq16 in proto.pending_hide_ext_seqs:
                    proto.pending_hide_ext_seqs.discard(seq16)
                    mb = bytearray(msg)
                    mb[8] = 0
                    mb[9] = 0
                    mb[10] = 0
                    mb[11] = 0
                    msg_out = bytes(mb)
            self._record_server_msg_locked(proto, msg_out, bo)
            if proto.u2c_already_sent > 0:
                skip = min(proto.u2c_already_sent, len(msg_out))
                proto.u2c_already_sent -= skip
                if skip < len(msg_out):
                    out_parts.append(msg_out[skip:])
            else:
                out_parts.append(msg_out)

        if not proto.pending_hide_ext_seqs:
            if len(proto.u2c_buf) > proto.u2c_already_sent:
                out_parts.append(bytes(proto.u2c_buf[proto.u2c_already_sent:]))
            proto.u2c_already_sent = 0
            proto.u2c_patching = False
        return b"".join(out_parts)

    def _record_client_request_locked(self, proto: _X11ChannelProto, pkt: bytes, bo: str) -> None:
        """Record client-space X11 state mutations from `pkt` (used in BOTH normal & translating modes!)."""
        op = pkt[0]
        sub = pkt[1]
        hdr = _req_header_len(pkt, bo)
        seq16 = proto.client_seq & 0xFFFF

        if op == 1 and len(pkt) >= hdr + 28:  # CreateWindow
            wid, parent = struct.unpack_from(f"{bo}II", pkt, hdr)
            x, y, w, h, bw, wclass = struct.unpack_from(f"{bo}hhHHHH", pkt, hdr + 8)
            visual, vmask = struct.unpack_from(f"{bo}II", pkt, hdr + 20)
            attrs = _parse_value_list(pkt, bo, vmask, hdr + 28, max_bit=14)
            order = self._next_create_order
            self._next_create_order += 1
            self._windows[wid] = _X11WindowState(
                wid=wid,
                owner_channel_id=proto.channel_id,
                parent=parent,
                depth=sub,
                x=x,
                y=y,
                width=w,
                height=h,
                border_width=bw,
                wclass=wclass,
                visual=visual,
                attrs=attrs,
                mapped=False,
                created_order=order,
            )
            if (
                self._on_window_event is not None
                and wclass != 2
                and (proto.old_root_window == 0 or parent == proto.old_root_window)
            ):
                up_wid = self.map_xid_c2s(wid) if proto.translating else wid
                self._pending_window_events.append(up_wid)
        elif op == 2 and len(pkt) >= hdr + 8:  # ChangeWindowAttributes
            wid, vmask = struct.unpack_from(f"{bo}II", pkt, hdr)
            vals = _parse_value_list(pkt, bo, vmask, hdr + 8, max_bit=14)
            wst = self._windows.get(wid)
            if wst is not None:
                wst.attrs.update(vals)
            elif wid == proto.old_root_window and 11 in vals:
                # Track CWEventMask (bit 11) selected on the root window (e.g. PropertyChange/Substructure)
                proto.root_event_mask = int(vals[11])
        elif op == 4 and len(pkt) >= hdr + 4:  # DestroyWindow
            wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            self._destroy_window_tree_locked(wid)
        elif op == 5 and len(pkt) >= hdr + 4:  # DestroySubwindows
            wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            for child in [w for w, st in list(self._windows.items()) if st.parent == wid]:
                self._destroy_window_tree_locked(child)
        elif op == 7 and len(pkt) >= hdr + 12:  # ReparentWindow
            wid, parent, x, y = struct.unpack_from(f"{bo}IIhh", pkt, hdr)
            wst = self._windows.get(wid)
            if wst is not None:
                wst.parent = parent
                wst.x = x
                wst.y = y
        elif op == 8 and len(pkt) >= hdr + 4:  # MapWindow
            wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            wst = self._windows.get(wid)
            if wst is not None:
                wst.mapped = True
                if (
                    self._on_window_event is not None
                    and wst.wclass != 2
                    and (proto.old_root_window == 0 or wst.parent == proto.old_root_window)
                ):
                    up_wid = self.map_xid_c2s(wid) if proto.translating else wid
                    self._pending_window_events.append(up_wid)
        elif op == 9 and len(pkt) >= hdr + 4:  # MapSubwindows
            wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            for st in self._windows.values():
                if st.parent == wid:
                    st.mapped = True
                    if (
                        self._on_window_event is not None
                        and st.wclass != 2
                        and (proto.old_root_window == 0 or st.parent == proto.old_root_window)
                    ):
                        up_wid = self.map_xid_c2s(st.wid) if proto.translating else st.wid
                        self._pending_window_events.append(up_wid)
        elif op == 10 and len(pkt) >= hdr + 4:  # UnmapWindow
            wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            wst = self._windows.get(wid)
            if wst is not None:
                wst.mapped = False
        elif op == 11 and len(pkt) >= hdr + 4:  # UnmapSubwindows
            wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            for st in self._windows.values():
                if st.parent == wid:
                    st.mapped = False
        elif op == 12 and len(pkt) >= hdr + 8:  # ConfigureWindow
            wid, vmask = struct.unpack_from(f"{bo}IH", pkt, hdr)
            wst = self._windows.get(wid)
            if wst is not None:
                vals = _parse_value_list(pkt, bo, vmask, hdr + 8, max_bit=6)
                if 0 in vals:
                    wst.x = struct.unpack("<h", struct.pack("<H", vals[0] & 0xFFFF))[0]
                if 1 in vals:
                    wst.y = struct.unpack("<h", struct.pack("<H", vals[1] & 0xFFFF))[0]
                if 2 in vals:
                    wst.width = vals[2] & 0xFFFF
                if 3 in vals:
                    wst.height = vals[3] & 0xFFFF
                if 4 in vals:
                    wst.border_width = vals[4] & 0xFFFF
        elif op == 16 and len(pkt) >= hdr + 4:  # InternAtom
            nlen = struct.unpack_from(f"{bo}H", pkt, hdr)[0]
            if hdr + 4 + nlen <= len(pkt):
                name = pkt[hdr + 4 : hdr + 4 + nlen].decode("latin1", errors="replace")
                proto.pending_obs[seq16] = ("intern_atom", name)
        elif op == 18 and len(pkt) >= hdr + 20:  # ChangeProperty
            mode = sub
            wid, prop_atom, type_atom = struct.unpack_from(f"{bo}III", pkt, hdr)
            fmt = pkt[hdr + 12]
            data_len = struct.unpack_from(f"{bo}I", pkt, hdr + 16)[0]
            unit = 1 if fmt == 8 else (2 if fmt == 16 else (4 if fmt == 32 else 0))
            raw_end = hdr + 20 + data_len * unit
            if unit > 0 and raw_end <= len(pkt):
                raw_data = pkt[hdr + 20 : raw_end]
                wst = self._windows.get(wid)
                if wst is not None and len(raw_data) <= 65536:
                    if mode == 0:  # Replace
                        wst.properties[prop_atom] = (type_atom, fmt, raw_data)
                    elif mode == 1 and prop_atom in wst.properties:  # Prepend
                        t0, f0, d0 = wst.properties[prop_atom]
                        if f0 == fmt and len(raw_data) + len(d0) <= 65536:
                            wst.properties[prop_atom] = (type_atom, fmt, raw_data + d0)
                    elif mode == 2 and prop_atom in wst.properties:  # Append
                        t0, f0, d0 = wst.properties[prop_atom]
                        if f0 == fmt and len(raw_data) + len(d0) <= 65536:
                            wst.properties[prop_atom] = (type_atom, fmt, d0 + raw_data)
        elif op == 19 and len(pkt) >= hdr + 8:  # DeleteProperty
            wid, prop_atom = struct.unpack_from(f"{bo}II", pkt, hdr)
            wst = self._windows.get(wid)
            if wst is not None:
                wst.properties.pop(prop_atom, None)
        elif op == 22 and len(pkt) >= hdr + 12:  # SetSelectionOwner
            self._note_client_space_time(struct.unpack_from(f"{bo}I", pkt, hdr + 8)[0])
        elif op == 26 and len(pkt) >= hdr + 20:  # GrabPointer
            self._note_client_space_time(struct.unpack_from(f"{bo}I", pkt, hdr + 16)[0])
        elif op == 31 and len(pkt) >= hdr + 8:  # GrabKeyboard
            self._note_client_space_time(struct.unpack_from(f"{bo}I", pkt, hdr + 4)[0])
        elif op == 42 and len(pkt) >= hdr + 8:  # SetInputFocus
            self._note_client_space_time(struct.unpack_from(f"{bo}I", pkt, hdr + 4)[0])
        elif op == 53 and len(pkt) >= hdr + 12:  # CreatePixmap
            pid, drawable, w, h = struct.unpack_from(f"{bo}IIHH", pkt, hdr)
            self._pixmaps[pid] = (proto.channel_id, sub, drawable, w, h)
        elif op == 54 and len(pkt) >= hdr + 4:  # FreePixmap
            pid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            self._pixmaps.pop(pid, None)
        elif op == 55 and len(pkt) >= hdr + 12:  # CreateGC
            gcid, drawable, vmask = struct.unpack_from(f"{bo}III", pkt, hdr)
            vals = _parse_value_list(pkt, bo, vmask, hdr + 12, max_bit=22)
            self._gcs[gcid] = (proto.channel_id, drawable, vals)
        elif op == 56 and len(pkt) >= hdr + 8:  # ChangeGC
            gcid, vmask = struct.unpack_from(f"{bo}II", pkt, hdr)
            entry = self._gcs.get(gcid)
            if entry is not None:
                entry[2].update(_parse_value_list(pkt, bo, vmask, hdr + 8, max_bit=22))
        elif op == 60 and len(pkt) >= hdr + 4:  # FreeGC
            gcid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            self._gcs.pop(gcid, None)
        elif op == 78 and len(pkt) >= hdr + 12:  # CreateColormap
            cmid, wid, visual = struct.unpack_from(f"{bo}III", pkt, hdr)
            self._colormaps[cmid] = (proto.channel_id, sub, wid, visual)
        elif op == 79 and len(pkt) >= hdr + 4:  # FreeColormap
            cmid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            self._colormaps.pop(cmid, None)
        elif op in (93, 94) and len(pkt) >= hdr + 4:  # CreateCursor / CreateGlyphCursor
            curid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            if len(pkt) <= 128:
                self._cursors[curid] = (proto.channel_id, op, pkt)
            if proto.translating:
                self._recreated_cursors.add(curid)
        elif op == 95 and len(pkt) >= hdr + 4:  # FreeCursor
            curid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
            self._cursors.pop(curid, None)
        elif op == 98 and len(pkt) >= hdr + 4:  # QueryExtension
            nlen = struct.unpack_from(f"{bo}H", pkt, hdr)[0]
            if hdr + 4 + nlen <= len(pkt):
                name = pkt[hdr + 4 : hdr + 4 + nlen].decode("latin1", errors="replace")
                proto.pending_obs[seq16] = ("query_ext", name)
                if self.hide_mit_shm and name == "MIT-SHM" and not proto.translating:
                    proto.pending_hide_ext_seqs.add(seq16)
        elif op >= 128:
            ext_name = proto.major_to_ext.get(op)
            if ext_name:
                if ext_name == "BIG-REQUESTS" and sub == 0:
                    proto.big_requests_enabled = True
                elif sub in _EXT_VERSION_SUBOPS.get(ext_name, ()) and len(pkt) <= 64:
                    # Deduplicate extension QueryVersion requests per channel
                    if not any(en == ext_name and raw[1] == sub for en, raw in proto.ext_version_reqs):
                        proto.ext_version_reqs.append((ext_name, pkt))
                elif ext_name == "XInputExtension" and sub == 46 and len(pkt) >= hdr + 8:
                    # XISelectEvents: wid(4), num_mask(2), pad(2), masks...
                    wid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
                    raw_masks = pkt[hdr + 4 :]
                    wst = self._windows.get(wid)
                    if wst is not None:
                        wst.xi_event_masks = [
                            (c, m) for (c, m) in wst.xi_event_masks if c != proto.channel_id
                        ]
                        wst.xi_event_masks.append((proto.channel_id, raw_masks))
                    elif wid == proto.old_root_window:
                        proto.root_xi_event_masks = raw_masks
                elif ext_name == "RANDR" and sub == 4 and len(pkt) >= hdr + 6:
                    # RRSelectInput: wid(4), enable(2)
                    wid, enable = struct.unpack_from(f"{bo}IH", pkt, hdr)
                    wst = self._windows.get(wid)
                    if wst is not None:
                        wst.rr_masks[proto.channel_id] = enable
                    elif wid == proto.old_root_window:
                        proto.root_rr_mask = int(enable)
                elif ext_name == "RENDER" and sub in (27, 31) and len(pkt) >= hdr + 4:
                    # RENDER CreateCursor(cid, ...) / CreateAnimCursor(cid, ...)
                    if proto.translating:
                        curid = struct.unpack_from(f"{bo}I", pkt, hdr)[0]
                        self._recreated_cursors.add(curid)

    def _destroy_window_tree_locked(self, wid: int) -> None:
        to_remove = [wid]
        while to_remove:
            cur = to_remove.pop()
            if cur in self._windows:
                self._windows.pop(cur, None)
                to_remove.extend([w for w, st in self._windows.items() if st.parent == cur])

    def _record_server_msg_locked(self, proto: _X11ChannelProto, msg: bytes, bo: str) -> None:
        raw_type = msg[0]
        mtype = raw_type & 0x7F
        if raw_type in (0, 1) and self._paused:
            if len(proto.paused_u2c_replies) < 64:
                proto.paused_u2c_replies.append(msg)
        # Observe X11 server timestamps (CARD32 ms) for monotonic cold-boot time translation
        if 2 <= mtype <= 8 and len(msg) >= 8:
            self._note_client_space_time(struct.unpack_from(f"{bo}I", msg, 4)[0])
        elif mtype == 28 and len(msg) >= 16:  # PropertyNotify
            self._note_client_space_time(struct.unpack_from(f"{bo}I", msg, 12)[0])
        elif mtype in (29, 30, 31) and len(msg) >= 8:  # Selection*
            self._note_client_space_time(struct.unpack_from(f"{bo}I", msg, 4)[0])
        elif mtype == 33 and len(msg) >= 20 and msg[1] == 32:  # ClientMessage (WM_TAKE_FOCUS)
            ctype = struct.unpack_from(f"{bo}I", msg, 8)[0]
            if self._atoms_by_id.get(ctype) == "WM_PROTOCOLS":
                proto_atom = struct.unpack_from(f"{bo}I", msg, 12)[0]
                if self._atoms_by_id.get(proto_atom) == "WM_TAKE_FOCUS":
                    self._note_client_space_time(struct.unpack_from(f"{bo}I", msg, 16)[0])
        elif mtype == 35 and len(msg) >= 16:  # GenericEvent (XI2)
            ext_maj = msg[1]
            if proto.major_to_ext.get(ext_maj) == "XInputExtension":
                evtype = struct.unpack_from(f"{bo}H", msg, 8)[0]
                if evtype in (2, 3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 15, 16, 17, 18, 19, 20):
                    self._note_client_space_time(struct.unpack_from(f"{bo}I", msg, 12)[0])
        if raw_type != 1:
            return
        seq16 = struct.unpack_from(f"{bo}H", msg, 2)[0]
        pend = proto.pending_obs.pop(seq16, None)
        if pend is None:
            return
        tag, meta = pend
        if tag == "intern_atom" and len(msg) >= 12:
            atom_id = struct.unpack_from(f"{bo}I", msg, 8)[0]
            if atom_id > 68:
                self._atoms_by_id[atom_id] = str(meta)
                self._atoms_by_name[str(meta)] = atom_id
        elif tag == "query_ext" and len(msg) >= 12:
            present = msg[8]
            major = msg[9]
            first_ev = msg[10]
            first_err = msg[11]
            if present and major >= 128:
                ext_name = str(meta)
                proto.extensions[ext_name] = (major, first_ev, first_err)
                proto.major_to_ext[major] = ext_name

    # ------------------------------------------------------------------
    # Bidirectional Translation (Active After Cold-Boot Reconnect)
    # ------------------------------------------------------------------
    def _process_c2u_translating_locked(self, proto: _X11ChannelProto, data: bytes) -> bytes:
        proto.c2u_buf.extend(data)
        bo = "<" if proto.byte_order == "l" else ">"
        out_parts: List[bytes] = []
        while True:
            pkt = _pop_complete_client_request(proto.c2u_buf, bo)
            if pkt is None:
                break
            proto.client_seq = (proto.client_seq + 1) & 0xFFFFFFFF
            proto.server_seq = (proto.server_seq + 1) & 0xFFFFFFFF
            # Keep client-space resource table up-to-date so subsequent reboots chain cleanly!
            self._record_client_request_locked(proto, pkt, bo)
            out_parts.append(self._translate_c2u_request_locked(proto, pkt, bo))
        return b"".join(out_parts)

    def _process_u2c_translating_locked(self, proto: _X11ChannelProto, data: bytes) -> bytes:
        proto.u2c_buf.extend(data)
        bo = "<" if proto.byte_order == "l" else ">"
        out_parts: List[bytes] = []
        while True:
            msg = _pop_complete_server_msg(proto.u2c_buf, bo)
            if msg is None:
                break
            out_parts.append(self._translate_u2c_msg_locked(proto, msg, bo))
        return b"".join(out_parts)

    def _patch_u32(self, buf: bytearray, bo: str, off: int, fn) -> None:
        if off + 4 <= len(buf):
            val = struct.unpack_from(f"{bo}I", buf, off)[0]
            nval = fn(val)
            if nval != val:
                struct.pack_into(f"{bo}I", buf, off, nval & 0xFFFFFFFF)

    def _rewrite_to_nop(self, buf: bytearray, hdr: int) -> None:
        """Replace an X11 request in-place with an equal-length core NoOperation (op=127)."""
        if len(buf) < hdr:
            return
        buf[0] = 127
        buf[1] = 0
        if len(buf) > hdr:
            buf[hdr:] = bytes(len(buf) - hdr)

    def _translate_value_list_in_place(
        self,
        buf: bytearray,
        bo: str,
        mask: int,
        values_off: int,
        xid_bits: Set[int],
        max_bit: int,
        cursor_bits: Optional[Set[int]] = None,
    ) -> None:
        off = values_off
        for bit in range(max_bit + 1):
            if mask & (1 << bit):
                if off + 4 > len(buf):
                    break
                if cursor_bits and bit in cursor_bits:
                    self._patch_u32(buf, bo, off, self.map_cursor_c2s)
                elif bit in xid_bits:
                    self._patch_u32(buf, bo, off, self.map_xid_c2s)
                off += 4

    def _translate_c2u_request_locked(self, proto: _X11ChannelProto, pkt: bytes, bo: str) -> bytes:
        buf = bytearray(pkt)
        op = buf[0]
        sub = buf[1]
        hdr = _req_header_len(pkt, bo)
        srv_seq16 = proto.server_seq & 0xFFFF

        # Track requests whose Replies need XID / Atom reverse-translation
        if op == 3:
            proto.pending_trans[srv_seq16] = ("get_win_attrs", None)
        elif op == 14:
            proto.pending_trans[srv_seq16] = ("get_geom", None)
        elif op == 15:
            proto.pending_trans[srv_seq16] = ("query_tree", None)
        elif op == 16 and len(pkt) >= hdr + 4:
            nlen = struct.unpack_from(f"{bo}H", pkt, hdr)[0]
            name = pkt[hdr + 4 : hdr + 4 + nlen].decode("latin1", errors="replace")
            proto.pending_trans[srv_seq16] = ("intern_atom", name)
        elif op == 20:
            proto.pending_trans[srv_seq16] = ("get_prop", None)
        elif op == 21:
            proto.pending_trans[srv_seq16] = ("list_props", None)
        elif op == 23:
            proto.pending_trans[srv_seq16] = ("get_sel_owner", None)
        elif op == 38:
            proto.pending_trans[srv_seq16] = ("query_pointer", None)
        elif op == 40:
            proto.pending_trans[srv_seq16] = ("translate_coords", None)
        elif op == 43:
            proto.pending_trans[srv_seq16] = ("get_input_focus", None)
        elif op == 98 and len(pkt) >= hdr + 4:
            nlen = struct.unpack_from(f"{bo}H", pkt, hdr)[0]
            name = pkt[hdr + 4 : hdr + 4 + nlen].decode("latin1", errors="replace")
            proto.pending_trans[srv_seq16] = ("query_ext", name)

        # Translate core X11 request fields
        if op == 1 and len(buf) >= hdr + 28:  # CreateWindow
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)       # wid
            self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)   # parent
            self._patch_u32(buf, bo, hdr + 20, self.map_xid_c2s)  # visual
            vmask = struct.unpack_from(f"{bo}I", buf, hdr + 24)[0]
            self._translate_value_list_in_place(
                buf, bo, vmask, hdr + 28, _WIN_ATTR_XID_BITS, 14, cursor_bits={14}
            )
        elif op == 2 and len(buf) >= hdr + 8:  # ChangeWindowAttributes
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            vmask = struct.unpack_from(f"{bo}I", buf, hdr + 4)[0]
            self._translate_value_list_in_place(
                buf, bo, vmask, hdr + 8, _WIN_ATTR_XID_BITS, 14, cursor_bits={14}
            )
        elif op == 12 and len(buf) >= hdr + 8:  # ConfigureWindow
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            vmask = struct.unpack_from(f"{bo}H", buf, hdr + 4)[0]
            self._translate_value_list_in_place(buf, bo, vmask, hdr + 8, {5}, 6)
        elif op == 17:  # GetAtomName
            self._patch_u32(buf, bo, hdr, self.map_atom_c2s)
        elif op == 18 and len(buf) >= hdr + 20:  # ChangeProperty
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
            orig_type = struct.unpack_from(f"{bo}I", buf, hdr + 8)[0]
            self._patch_u32(buf, bo, hdr + 8, self.map_atom_c2s)
            fmt = buf[hdr + 12]
            cnt = struct.unpack_from(f"{bo}I", buf, hdr + 16)[0]
            if fmt == 32 and orig_type == _ATOM_ATOM:
                for i in range(cnt):
                    self._patch_u32(buf, bo, hdr + 20 + i * 4, self.map_atom_c2s)
            elif fmt == 32 and orig_type == _ATOM_WINDOW:
                for i in range(cnt):
                    self._patch_u32(buf, bo, hdr + 20 + i * 4, self.map_xid_c2s)
        elif op == 19:  # DeleteProperty
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
        elif op == 20:  # GetProperty
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
            self._patch_u32(buf, bo, hdr + 8, self.map_atom_c2s)
        elif op == 22:  # SetSelectionOwner
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
            self._patch_u32(buf, bo, hdr + 8, self.map_time_c2s)
        elif op == 23:  # GetSelectionOwner
            self._patch_u32(buf, bo, hdr, self.map_atom_c2s)
        elif op == 24:  # ConvertSelection
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
            self._patch_u32(buf, bo, hdr + 8, self.map_atom_c2s)
            self._patch_u32(buf, bo, hdr + 12, self.map_atom_c2s)
            self._patch_u32(buf, bo, hdr + 16, self.map_time_c2s)
        elif op == 25 and len(buf) >= hdr + 40:  # SendEvent
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            ev_off = hdr + 8
            ev_code = buf[ev_off] & 0x7F
            if ev_code == 33:  # ClientMessage
                self._patch_u32(buf, bo, ev_off + 4, self.map_xid_c2s)
                orig_type = struct.unpack_from(f"{bo}I", buf, ev_off + 8)[0]
                self._patch_u32(buf, bo, ev_off + 8, self.map_atom_c2s)
                tname = self._atoms_by_id.get(orig_type, "")
                if buf[ev_off + 1] == 32 and tname in ("WM_PROTOCOLS", "_NET_WM_STATE"):
                    orig_proto0 = struct.unpack_from(f"{bo}I", buf, ev_off + 12)[0]
                    is_take_focus = (
                        tname == "WM_PROTOCOLS"
                        and self._atoms_by_id.get(orig_proto0) == "WM_TAKE_FOCUS"
                    )
                    for j in range(5):
                        d_off = ev_off + 12 + j * 4
                        if is_take_focus and j == 1:
                            self._patch_u32(
                                buf, bo, d_off, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
                            )
                            continue
                        val = struct.unpack_from(f"{bo}I", buf, d_off)[0]
                        if val > 68 and val in self._atom_c2s:
                            struct.pack_into(f"{bo}I", buf, d_off, self._atom_c2s[val])
            elif ev_code == 31:  # SelectionNotify
                self._patch_u32(buf, bo, ev_off + 4, self.map_time_c2s)
                self._patch_u32(buf, bo, ev_off + 8, self.map_xid_c2s)
                self._patch_u32(buf, bo, ev_off + 12, self.map_atom_c2s)
                self._patch_u32(buf, bo, ev_off + 16, self.map_atom_c2s)
                self._patch_u32(buf, bo, ev_off + 20, self.map_atom_c2s)
        elif op in (26, 28):  # GrabPointer, GrabButton
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 8, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 12, self.map_cursor_c2s)
            if op == 26:
                self._patch_u32(
                    buf, bo, hdr + 16, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
                )
        elif op in (27, 32, 35):  # UngrabPointer, UngrabKeyboard, AllowEvents
            self._patch_u32(
                buf, bo, hdr, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
            )
        elif op == 29:  # UngrabButton
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
        elif op == 30:  # ChangeActivePointerGrab
            self._patch_u32(buf, bo, hdr, self.map_cursor_c2s)
            self._patch_u32(
                buf, bo, hdr + 4, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
            )
        elif op in (31, 33, 34):  # GrabKeyboard, GrabKey, UngrabKey
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            if op == 31:
                self._patch_u32(
                    buf, bo, hdr + 4, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
                )
        elif op == 42:  # SetInputFocus: focus(4) + time(4)
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(
                buf, bo, hdr + 4, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
            )
        elif op == 55 and len(buf) >= hdr + 12:  # CreateGC
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
            vmask = struct.unpack_from(f"{bo}I", buf, hdr + 8)[0]
            self._translate_value_list_in_place(buf, bo, vmask, hdr + 12, _GC_ATTR_XID_BITS, 22)
        elif op == 56 and len(buf) >= hdr + 8:  # ChangeGC
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            vmask = struct.unpack_from(f"{bo}I", buf, hdr + 4)[0]
            self._translate_value_list_in_place(buf, bo, vmask, hdr + 8, _GC_ATTR_XID_BITS, 22)
        elif op == 95 and len(buf) >= hdr + 4:  # FreeCursor
            curid = struct.unpack_from(f"{bo}I", buf, hdr)[0]
            if curid not in self._recreated_cursors:
                self._rewrite_to_nop(buf, hdr)
            else:
                self._recreated_cursors.discard(curid)
                self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
        elif op == 96 and len(buf) >= hdr + 4:  # RecolorCursor
            curid = struct.unpack_from(f"{bo}I", buf, hdr)[0]
            if curid not in self._recreated_cursors:
                self._rewrite_to_nop(buf, hdr)
            else:
                self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
        elif op in _CORE_OP_SINGLE_XID_AT_4:
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
        elif op in _CORE_OP_TWO_XIDS_AT_4_8:
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
        elif op in _CORE_OP_THREE_XIDS_AT_4_8_12:
            self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
            self._patch_u32(buf, bo, hdr + 8, self.map_xid_c2s)
        elif op >= 128:
            ext_name = proto.major_to_ext.get(op)
            new_major = proto.ext_major_c2s.get(op, op)
            buf[0] = new_major & 0xFF
            if ext_name == "XInputExtension":
                if sub == 40:  # XIQueryPointer
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    proto.pending_trans[srv_seq16] = ("xi_query_pointer", None)
                elif sub == 41:  # XIWarpPointer
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                elif sub in (46, 59, 61):  # XISelectEvents / XIGetSelectedEvents / XIBarrierRelease
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub == 51:  # XIGrabDevice
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(
                        buf, bo, hdr + 4, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
                    )
                    self._patch_u32(buf, bo, hdr + 8, self.map_cursor_c2s)
                elif sub in (52, 53):  # XIUngrabDevice / XIAllowEvents
                    self._patch_u32(
                        buf, bo, hdr, lambda t: self.map_time_c2s(t, clamp_future_to_current=True)
                    )
                elif sub == 54:  # XIPassiveGrabDevice
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 8, self.map_cursor_c2s)
                elif sub == 55:  # XIPassiveUngrabDevice
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub in (57, 58):  # XIChangeProperty / XIDeleteProperty
                    self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
                    if sub == 57:
                        self._patch_u32(buf, bo, hdr + 8, self.map_atom_c2s)
            elif ext_name == "XFIXES":
                if sub == 2:  # SelectSelectionInput
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 4, self.map_atom_c2s)
                elif sub in (3, 5, 10, 29, 30, 32):
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub in (6, 7, 8, 9, 19):
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                elif sub == 21:  # SetWindowShapeRegion
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 12, self.map_xid_c2s)
                elif sub == 23 and len(buf) >= hdr + 4:  # SetCursorName
                    curid = struct.unpack_from(f"{bo}I", buf, hdr)[0]
                    if curid not in self._recreated_cursors:
                        self._rewrite_to_nop(buf, hdr)
                    else:
                        self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub == 26 and len(buf) >= hdr + 8:  # ChangeCursor
                    src_c = struct.unpack_from(f"{bo}I", buf, hdr)[0]
                    dst_c = struct.unpack_from(f"{bo}I", buf, hdr + 4)[0]
                    if src_c not in self._recreated_cursors or dst_c not in self._recreated_cursors:
                        self._rewrite_to_nop(buf, hdr)
                    else:
                        self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                        self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                elif sub == 31:  # CreatePointerBarrier
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
            elif ext_name == "RANDR":
                if sub in (4, 5, 8, 25, 42):
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            elif ext_name == "SHAPE":
                if sub in (1, 4, 5, 6, 7, 8):
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub in (2, 3):
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 12, self.map_xid_c2s)
            elif ext_name == "SYNC":
                if sub in (2, 3, 4, 5, 6, 8, 9, 11, 15, 16, 17, 18):
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub == 14:  # CreateFence
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
            elif ext_name == "Composite":
                if sub in (1, 2, 3, 4, 7, 8):
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
            elif ext_name == "RENDER":
                # Translate Picture / Drawable / Cursor XIDs used by Wine `winex11.so` + `libXcursor`
                if sub in (4, 27):  # CreatePicture(pid, drawable, fmt, ...) / CreateCursor(cid, source_pic, x, y)
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                elif sub in (5, 6, 7, 28, 30, 33, 34, 35, 36):  # Change/Clip/Free/Transform/Filter/Solid/Gradient
                    self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                elif sub == 8:  # Composite(op+pad, src, mask, dst)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 8, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 12, self.map_xid_c2s)
                elif sub in (10, 11, 12, 13):  # Trapezoids/Triangles/TriStrip/TriFan(op+pad, src, dst)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                    self._patch_u32(buf, bo, hdr + 8, self.map_xid_c2s)
                elif sub == 26:  # FillRectangles(op+pad, dst)
                    self._patch_u32(buf, bo, hdr + 4, self.map_xid_c2s)
                elif sub == 31:  # CreateAnimCursor(cid, [cursor, delay]...)
                    cid_anim = struct.unpack_from(f"{bo}I", buf, hdr)[0] if len(buf) >= hdr + 4 else 0
                    missing_elem = False
                    for off in range(hdr + 4, len(buf) - 7, 8):
                        ec = struct.unpack_from(f"{bo}I", buf, off)[0]
                        if ec != 0 and ec not in self._recreated_cursors:
                            missing_elem = True
                            break
                    if missing_elem:
                        self._recreated_cursors.discard(cid_anim)
                        self._rewrite_to_nop(buf, hdr)
                    else:
                        self._patch_u32(buf, bo, hdr, self.map_xid_c2s)
                        for off in range(hdr + 4, len(buf) - 7, 8):
                            self._patch_u32(buf, bo, off, self.map_xid_c2s)

        return bytes(buf)

    def _translate_u2c_msg_locked(self, proto: _X11ChannelProto, msg: bytes, bo: str) -> bytes:
        buf = bytearray(msg)
        raw_type = buf[0]
        mtype = raw_type & 0x7F
        send_bit = raw_type & 0x80

        # Rewrite 16-bit sequence number on EVERY Error, Reply, and Event (except KeymapNotify = 11)
        srv_seq16 = 0
        if mtype != 11 and len(buf) >= 4:
            srv_seq16 = struct.unpack_from(f"{bo}H", buf, 2)[0]
            cli_seq16 = (srv_seq16 + proto.seq_delta) & 0xFFFF
            struct.pack_into(f"{bo}H", buf, 2, cli_seq16)

        if raw_type == 0:  # Error
            err_code = buf[1]
            if err_code >= 128 and err_code in proto.ext_error_s2c:
                buf[1] = proto.ext_error_s2c[err_code] & 0xFF
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
            maj = buf[10]
            if maj >= 128 and maj in proto.ext_major_s2c:
                buf[10] = proto.ext_major_s2c[maj] & 0xFF
            proto.pending_trans.pop(srv_seq16, None)
            out_msg = bytes(buf)
            if self._paused and len(proto.paused_u2c_replies) < 64:
                proto.paused_u2c_replies.append(out_msg)
            return out_msg

        if raw_type == 1:  # Reply
            pend = proto.pending_trans.pop(srv_seq16, None)
            if pend is not None:
                tag, meta = pend
                if tag == "get_win_attrs":
                    self._patch_u32(buf, bo, 20, self.map_xid_s2c)  # colormap
                elif tag == "get_geom":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)   # root
                elif tag == "query_tree":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)   # root
                    self._patch_u32(buf, bo, 12, self.map_xid_s2c)  # parent
                    n_kids = struct.unpack_from(f"{bo}H", buf, 16)[0]
                    for i in range(n_kids):
                        self._patch_u32(buf, bo, 32 + i * 4, self.map_xid_s2c)
                elif tag == "intern_atom":
                    new_atom = struct.unpack_from(f"{bo}I", buf, 8)[0]
                    name = str(meta)
                    if new_atom > 68:
                        old_atom = self._atoms_by_name.get(name)
                        if old_atom is not None:
                            self._atom_c2s[old_atom] = new_atom
                            self._atom_s2c[new_atom] = old_atom
                            struct.pack_into(f"{bo}I", buf, 8, old_atom)
                        else:
                            # Brand-new atom interned after cold boot; keep identity if unused
                            if new_atom not in self._atoms_by_id:
                                self._atoms_by_id[new_atom] = name
                                self._atoms_by_name[name] = new_atom
                            else:
                                self._patch_u32(buf, bo, 8, self.map_atom_s2c)
                elif tag == "get_prop":
                    fmt = buf[1]
                    srv_type = struct.unpack_from(f"{bo}I", buf, 8)[0]
                    cli_type = self.map_atom_s2c(srv_type)
                    struct.pack_into(f"{bo}I", buf, 8, cli_type)
                    cnt = struct.unpack_from(f"{bo}I", buf, 16)[0]
                    if fmt == 32 and cli_type == _ATOM_ATOM:
                        for i in range(cnt):
                            self._patch_u32(buf, bo, 32 + i * 4, self.map_atom_s2c)
                    elif fmt == 32 and cli_type == _ATOM_WINDOW:
                        for i in range(cnt):
                            self._patch_u32(buf, bo, 32 + i * 4, self.map_xid_s2c)
                elif tag == "list_props":
                    n_atoms = struct.unpack_from(f"{bo}H", buf, 8)[0]
                    for i in range(n_atoms):
                        self._patch_u32(buf, bo, 32 + i * 4, self.map_atom_s2c)
                elif tag == "get_sel_owner":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)
                elif tag == "query_pointer":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)
                    self._patch_u32(buf, bo, 12, self.map_xid_s2c)
                elif tag == "translate_coords":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)
                elif tag == "get_input_focus":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)
                elif tag == "xi_query_pointer":
                    self._patch_u32(buf, bo, 8, self.map_xid_s2c)
                    self._patch_u32(buf, bo, 12, self.map_xid_s2c)
                elif tag == "query_ext":
                    name = str(meta)
                    if self.hide_mit_shm and name == "MIT-SHM":
                        buf[8] = 0
                        buf[9] = 0
                        buf[10] = 0
                        buf[11] = 0
                    else:
                        present = buf[8]
                        if present and name in proto.extensions:
                            old_maj, old_ev, old_err = proto.extensions[name]
                            new_maj, new_ev, new_err = buf[9], buf[10], buf[11]
                            if new_maj >= 128:
                                proto.ext_major_c2s[old_maj] = new_maj
                                proto.ext_major_s2c[new_maj] = old_maj
                            buf[9] = old_maj
                            buf[10] = old_ev
                            buf[11] = old_err
            out_msg = bytes(buf)
            if self._paused and len(proto.paused_u2c_replies) < 64:
                proto.paused_u2c_replies.append(out_msg)
            return out_msg

        # GenericEvent (type 35: XI2, Present, etc.)
        if mtype == 35:
            new_ext = buf[1]
            old_ext = proto.ext_major_s2c.get(new_ext, new_ext)
            buf[1] = old_ext & 0xFF
            ext_name = proto.major_to_ext.get(old_ext, "")
            if ext_name == "XInputExtension" and len(buf) >= 16:
                evtype = struct.unpack_from(f"{bo}H", buf, 8)[0]
                if evtype in (2, 3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 15, 16, 17, 18, 19, 20):
                    self._patch_u32(buf, bo, 12, self.map_time_s2c)
                    self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, 12)[0])
                if len(buf) >= 32 and evtype in (2, 3, 4, 5, 6, 7, 8, 9, 10, 18, 19, 20):
                    self._patch_u32(buf, bo, 20, self.map_xid_s2c)  # root
                    self._patch_u32(buf, bo, 24, self.map_xid_s2c)  # event
                    self._patch_u32(buf, bo, 28, self.map_xid_s2c)  # child
            return bytes(buf)

        # Extension events (64..127)
        if mtype >= 64:
            if mtype in proto.ext_event_s2c:
                buf[0] = (proto.ext_event_s2c[mtype] & 0x7F) | send_bit
            return bytes(buf)

        # Core Events (2..34)
        if 2 <= mtype <= 8:  # Key/Button/Motion/Enter/Leave
            self._patch_u32(buf, bo, 4, self.map_time_s2c)
            self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, 4)[0])
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)   # root
            self._patch_u32(buf, bo, 12, self.map_xid_s2c)  # event
            self._patch_u32(buf, bo, 16, self.map_xid_s2c)  # child
        elif mtype in (9, 10, 12, 13, 14, 15, 25):
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
        elif mtype in (16, 17, 18, 19, 20, 24, 26, 27):
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)
        elif mtype in (21, 22, 23):
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)
            self._patch_u32(buf, bo, 12, self.map_xid_s2c)
        elif mtype == 28:  # PropertyNotify
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
            self._patch_u32(buf, bo, 8, self.map_atom_s2c)
            self._patch_u32(buf, bo, 12, self.map_time_s2c)
            self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, 12)[0])
        elif mtype == 29:  # SelectionClear
            self._patch_u32(buf, bo, 4, self.map_time_s2c)
            self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, 4)[0])
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)
            self._patch_u32(buf, bo, 12, self.map_atom_s2c)
        elif mtype == 30:  # SelectionRequest
            self._patch_u32(buf, bo, 4, self.map_time_s2c)
            self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, 4)[0])
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)
            self._patch_u32(buf, bo, 12, self.map_xid_s2c)
            self._patch_u32(buf, bo, 16, self.map_atom_s2c)
            self._patch_u32(buf, bo, 20, self.map_atom_s2c)
            self._patch_u32(buf, bo, 24, self.map_atom_s2c)
        elif mtype == 31:  # SelectionNotify
            self._patch_u32(buf, bo, 4, self.map_time_s2c)
            self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, 4)[0])
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)
            self._patch_u32(buf, bo, 12, self.map_atom_s2c)
            self._patch_u32(buf, bo, 16, self.map_atom_s2c)
            self._patch_u32(buf, bo, 20, self.map_atom_s2c)
        elif mtype == 32:  # ColormapNotify
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
            self._patch_u32(buf, bo, 8, self.map_xid_s2c)
        elif mtype == 33:  # ClientMessage
            self._patch_u32(buf, bo, 4, self.map_xid_s2c)
            srv_type = struct.unpack_from(f"{bo}I", buf, 8)[0]
            cli_type = self.map_atom_s2c(srv_type)
            struct.pack_into(f"{bo}I", buf, 8, cli_type)
            tname = self._atoms_by_id.get(cli_type, "")
            if buf[1] == 32 and tname in ("WM_PROTOCOLS", "_NET_WM_STATE"):
                srv_d0 = struct.unpack_from(f"{bo}I", buf, 12)[0]
                cli_d0 = self.map_atom_s2c(srv_d0) if srv_d0 > 68 else srv_d0
                is_take_focus = (
                    tname == "WM_PROTOCOLS" and self._atoms_by_id.get(cli_d0) == "WM_TAKE_FOCUS"
                )
                for j in range(5):
                    d_off = 12 + j * 4
                    if is_take_focus and j == 1:
                        self._patch_u32(buf, bo, d_off, self.map_time_s2c)
                        self._note_client_space_time(struct.unpack_from(f"{bo}I", buf, d_off)[0])
                        continue
                    val = struct.unpack_from(f"{bo}I", buf, d_off)[0]
                    if val > 68 and val in self._atom_s2c:
                        struct.pack_into(f"{bo}I", buf, d_off, self._atom_s2c[val])

        return bytes(buf)

    # ------------------------------------------------------------------
    # State Export (called right before CRIU dump!)
    # ------------------------------------------------------------------
    def export_state(self, allowed_inodes: Optional[Set[int]] = None) -> Dict[str, Any]:
        """Serialize all active X11 channels and live resources to a JSON-safe dict."""
        with self._lock:
            channels_out: List[Dict[str, Any]] = []
            live_cids: Set[int] = set()
            for cid in sorted(self._channels):
                ch = self._channels[cid]
                if ch.upstream_sock is None or ch.client_peer_inode is None:
                    continue
                if allowed_inodes is not None and ch.client_peer_inode not in allowed_inodes:
                    continue
                proto = self._protos.get(cid)
                if proto is None or not proto.server_setup_done:
                    continue
                live_cids.add(cid)
                channels_out.append(
                    {
                        "channel_id": cid,
                        "client_peer_inode": int(ch.client_peer_inode),
                        "byte_order": proto.byte_order,
                        "old_resource_base": proto.old_resource_base,
                        "old_resource_mask": proto.old_resource_mask,
                        "old_root_window": proto.old_root_window,
                        "old_default_colormap": proto.old_default_colormap,
                        "old_root_visual": proto.old_root_visual,
                        "client_seq": proto.client_seq,
                        "big_requests_enabled": proto.big_requests_enabled,
                        "extensions": {
                            name: [maj, ev, err] for name, (maj, ev, err) in proto.extensions.items()
                        },
                        "ext_version_reqs": [
                            [name, base64.b64encode(raw).decode("ascii")]
                            for name, raw in proto.ext_version_reqs
                        ],
                        "root_xi_event_masks": (
                            base64.b64encode(proto.root_xi_event_masks).decode("ascii")
                            if proto.root_xi_event_masks is not None
                            else None
                        ),
                        "root_rr_mask": proto.root_rr_mask,
                        "root_event_mask": proto.root_event_mask,
                        "buffered_u2c_replies": [
                            base64.b64encode(r).decode("ascii") for r in proto.paused_u2c_replies
                        ],
                    }
                )

            windows_out: List[Dict[str, Any]] = []
            for wst in sorted(self._windows.values(), key=lambda w: w.created_order):
                if wst.owner_channel_id not in live_cids:
                    continue
                windows_out.append(
                    {
                        "wid": wst.wid,
                        "owner_channel_id": wst.owner_channel_id,
                        "parent": wst.parent,
                        "depth": wst.depth,
                        "x": wst.x,
                        "y": wst.y,
                        "width": wst.width,
                        "height": wst.height,
                        "border_width": wst.border_width,
                        "wclass": wst.wclass,
                        "visual": wst.visual,
                        "attrs": {str(k): int(v) for k, v in wst.attrs.items()},
                        "mapped": wst.mapped,
                        "properties": {
                            str(pa): [int(ta), int(fmt), base64.b64encode(raw).decode("ascii")]
                            for pa, (ta, fmt, raw) in wst.properties.items()
                        },
                        "xi_event_masks": [
                            [c, base64.b64encode(m).decode("ascii")]
                            for c, m in wst.xi_event_masks
                            if c in live_cids
                        ],
                        "rr_masks": {
                            str(c): int(m) for c, m in wst.rr_masks.items() if c in live_cids
                        },
                        "created_order": wst.created_order,
                    }
                )

            pixmaps_out = [
                [pid, cid, depth, drawable, w, h]
                for pid, (cid, depth, drawable, w, h) in self._pixmaps.items()
                if cid in live_cids
            ]
            gcs_out = [
                [gcid, cid, drawable, {str(k): int(v) for k, v in vals.items()}]
                for gcid, (cid, drawable, vals) in self._gcs.items()
                if cid in live_cids
            ]
            cmaps_out = [
                [cmid, cid, alloc, wid, visual]
                for cmid, (cid, alloc, wid, visual) in self._colormaps.items()
                if cid in live_cids
            ]
            cursors_out = [
                [curid, cid, op, base64.b64encode(raw).decode("ascii")]
                for curid, (cid, op, raw) in self._cursors.items()
                if cid in live_cids
            ]

            return {
                "version": 1,
                "xid_mask": self._xid_mask,
                "last_server_time": int(self._last_server_time),
                "atoms": {str(k): v for k, v in self._atoms_by_id.items()},
                "channels": channels_out,
                "windows": windows_out,
                "pixmaps": pixmaps_out,
                "gcs": gcs_out,
                "colormaps": cmaps_out,
                "cursors": cursors_out,
            }

    # ------------------------------------------------------------------
    # Cold-Boot Reconnect & Replay (called on fresh boot BEFORE criu restore!)
    # ------------------------------------------------------------------
    def cold_reconnect_from_state(
        self,
        state: Dict[str, Any],
        xauth_path: Optional[Path] = None,
        upstream_display_num: str = "0",
        defer_map_windows: Optional[Set[int]] = None,
        steam_game_id: int = 0,
    ) -> Dict[int, int]:
        """Reconnect all saved X11 channels to the new boot's X11 server, replay resources,
        and arm bidirectional wire translation. Returns `{old_window_id: new_window_id}`.

        Any client-space window IDs in `defer_map_windows` (e.g. top-level game windows that
        were withdrawn via `hide_windows()` before suspend) are created with all properties &
        input masks intact, but left unmapped until `show_windows()` maps them AFTER `THAW` —
        so Gamescope/Xwayland delivers fresh live `MapNotify` + `WM_TAKE_FOCUS` + `FocusIn`
        once the game process is actually running!
        """
        auth_name, auth_data = _read_xauth_cookie(xauth_path, upstream_display_num)
        channels_spec: List[Dict[str, Any]] = list(state.get("channels") or [])
        if not channels_spec:
            return {}
        defer_set: Set[int] = {int(w) for w in (defer_map_windows or ())}
        old_last_time = int(state.get("last_server_time") or 0) & 0xFFFFFFFF

        with self._lock:
            self._paused = True
            self._xid_mask = int(state.get("xid_mask") or 0x001FFFFF)
            self._last_server_time = old_last_time
            self._time_offset = 0
            self._reconnect_server_time = 0
            self._reconnect_mono = 0.0
            self._atoms_by_id = {int(k): str(v) for k, v in (state.get("atoms") or {}).items()}
            self._atoms_by_name = {v: k for k, v in self._atoms_by_id.items()}
            self._xid_base_c2s.clear()
            self._xid_base_s2c.clear()
            self._special_xid_c2s.clear()
            self._special_xid_s2c.clear()
            self._atom_c2s.clear()
            self._atom_s2c.clear()
            self._window_remap.clear()
            self._recreated_cursors.clear()

        # Phase 1: Open fresh upstream sockets & perform X11 Setup + Extension/Version/Atom replay
        opened: List[Tuple[int, _ProxyChannel, _X11ChannelProto, Dict[str, Any]]] = []
        atoms_replayed = False
        server_time_probed = False
        new_steam_game_atom = 0
        steam_game_int = int(steam_game_id or 0)

        for ch_spec in channels_spec:
            old_cid = int(ch_spec["channel_id"])
            peer_ino = int(ch_spec["client_peer_inode"])
            byte_order = str(ch_spec.get("byte_order") or "l")
            bo = "<" if byte_order == "l" else ">"

            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.settimeout(4.0)
            try:
                up.connect(str(self.upstream_path))
                try:
                    srv_info = _perform_x11_setup(up, byte_order, auth_name, auth_data, timeout=4.0)
                except RuntimeError:
                    # Retry with empty auth in case local Gamescope Xwayland uses no-auth local sockets
                    if auth_name:
                        up.close()
                        up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        up.settimeout(4.0)
                        up.connect(str(self.upstream_path))
                        srv_info = _perform_x11_setup(up, byte_order, b"", b"", timeout=4.0)
                    else:
                        raise
            except Exception:
                try:
                    up.close()
                except OSError:
                    pass
                continue

            proto = _X11ChannelProto(
                channel_id=old_cid,
                byte_order=byte_order,
                client_setup_done=True,
                server_setup_done=True,
                old_resource_base=int(ch_spec.get("old_resource_base") or 0),
                old_resource_mask=int(ch_spec.get("old_resource_mask") or 0x001FFFFF),
                old_root_window=int(ch_spec.get("old_root_window") or 0),
                old_default_colormap=int(ch_spec.get("old_default_colormap") or 0),
                old_root_visual=int(ch_spec.get("old_root_visual") or 0),
                client_seq=int(ch_spec.get("client_seq") or 0),
                big_requests_enabled=bool(ch_spec.get("big_requests_enabled", False)),
                translating=True,
                new_resource_base=int(srv_info.get("resource_id_base") or 0),
                new_resource_mask=int(srv_info.get("resource_id_mask") or 0x001FFFFF),
                new_root_window=int(srv_info.get("root_window") or 0),
                new_default_colormap=int(srv_info.get("default_colormap") or 0),
                new_root_visual=int(srv_info.get("root_visual") or 0),
            )
            for name, vals in (ch_spec.get("extensions") or {}).items():
                if len(vals) >= 3:
                    proto.extensions[name] = (int(vals[0]), int(vals[1]), int(vals[2]))
                    proto.major_to_ext[int(vals[0])] = name
            for item in ch_spec.get("ext_version_reqs") or []:
                if len(item) == 2:
                    proto.ext_version_reqs.append((str(item[0]), base64.b64decode(item[1])))

            # Register global XID base & special ID mappings
            if proto.old_resource_base and proto.new_resource_base:
                self._xid_base_c2s[proto.old_resource_base] = proto.new_resource_base
                self._xid_base_s2c[proto.new_resource_base] = proto.old_resource_base
            for old_id, new_id in (
                (proto.old_root_window, proto.new_root_window),
                (proto.old_default_colormap, proto.new_default_colormap),
                (proto.old_root_visual, proto.new_root_visual),
            ):
                if old_id and new_id and old_id != new_id:
                    self._special_xid_c2s[old_id] = new_id
                    self._special_xid_s2c[new_id] = old_id

            # Replay QueryExtension, BIG-REQUESTS, extension QueryVersion, and InternAtom safely
            try:
                for ext_name, (old_maj, old_ev, old_err) in proto.extensions.items():
                    if self.hide_mit_shm and ext_name == "MIT-SHM":
                        continue
                    nb = ext_name.encode("latin1", errors="ignore")
                    pad = b"\x00" * (_pad4(len(nb)) - len(nb))
                    req_words = (8 + len(nb) + len(pad)) // 4
                    req = struct.pack(f"{bo}BBHHH", 98, 0, req_words, len(nb), 0) + nb + pad
                    _send_all_blocking(up, req)
                    proto.server_seq += 1
                    rep = self._read_reply_for_seq(up, bo, proto.server_seq)
                    if rep and rep[0] == 1 and rep[8]:
                        new_maj, new_ev, new_err = rep[9], rep[10], rep[11]
                        proto.ext_major_c2s[old_maj] = new_maj
                        proto.ext_major_s2c[new_maj] = old_maj
                        if new_ev and old_ev and new_ev != old_ev:
                            for off in range(16):
                                proto.ext_event_s2c[new_ev + off] = old_ev + off
                        if new_err and old_err and new_err != old_err:
                            for off in range(16):
                                proto.ext_error_s2c[new_err + off] = old_err + off

                # Replay BIG-REQUESTS enable if previously enabled
                if proto.big_requests_enabled and "BIG-REQUESTS" in proto.extensions:
                    old_maj = proto.extensions["BIG-REQUESTS"][0]
                    new_maj = proto.ext_major_c2s.get(old_maj, old_maj)
                    _send_all_blocking(up, struct.pack(f"{bo}BBH", new_maj, 0, 1))
                    proto.server_seq += 1
                    self._read_reply_for_seq(up, bo, proto.server_seq)

                # Replay extension QueryVersion handshakes
                for ext_name, raw_req in proto.ext_version_reqs:
                    if ext_name not in proto.extensions:
                        continue
                    old_maj = proto.extensions[ext_name][0]
                    new_maj = proto.ext_major_c2s.get(old_maj, old_maj)
                    patched = bytearray(raw_req)
                    patched[0] = new_maj & 0xFF
                    _send_all_blocking(up, bytes(patched))
                    proto.server_seq += 1
                    self._read_reply_for_seq(up, bo, proto.server_seq)

                # Replay root-window input/RandR/event-mask subscriptions (critical for Wine
                # winex11.drv XI_RawMotion raw mouse input & SDL2 display notifications!)
                rxi_b64 = ch_spec.get("root_xi_event_masks")
                if rxi_b64 and "XInputExtension" in proto.extensions and proto.new_root_window:
                    raw_masks = base64.b64decode(str(rxi_b64))
                    proto.root_xi_event_masks = raw_masks
                    old_maj = proto.extensions["XInputExtension"][0]
                    new_maj = proto.ext_major_c2s.get(old_maj, old_maj)
                    total_words = (8 + len(raw_masks)) // 4
                    xreq = struct.pack(f"{bo}BBHI", new_maj, 46, total_words, proto.new_root_window) + raw_masks
                    _send_all_blocking(up, xreq)
                    proto.server_seq += 1
                rrr = ch_spec.get("root_rr_mask")
                if rrr is not None and "RANDR" in proto.extensions and proto.new_root_window:
                    proto.root_rr_mask = int(rrr)
                    old_maj = proto.extensions["RANDR"][0]
                    new_maj = proto.ext_major_c2s.get(old_maj, old_maj)
                    rreq = struct.pack(
                        f"{bo}BBHIHH", new_maj, 4, 3, proto.new_root_window, int(rrr) & 0xFFFF, 0
                    )
                    _send_all_blocking(up, rreq)
                    proto.server_seq += 1
                rem = ch_spec.get("root_event_mask")
                if rem is not None and proto.new_root_window:
                    proto.root_event_mask = int(rem)
                    vmask, vbytes = _pack_value_list(bo, {11: int(rem)})
                    creq = struct.pack(
                        f"{bo}BBHII", 2, 0, 3 + (len(vbytes) // 4), proto.new_root_window, vmask
                    ) + vbytes
                    _send_all_blocking(up, creq)
                    proto.server_seq += 1

                # Replay all InternAtom calls ONCE on the first connected channel
                if not atoms_replayed and self._atoms_by_id:
                    for old_atom_id, aname in sorted(self._atoms_by_id.items()):
                        nb = aname.encode("latin1", errors="ignore")
                        pad = b"\x00" * (_pad4(len(nb)) - len(nb))
                        req_words = (8 + len(nb) + len(pad)) // 4
                        req = struct.pack(f"{bo}BBHHH", 16, 0, req_words, len(nb), 0) + nb + pad
                        _send_all_blocking(up, req)
                        proto.server_seq += 1
                        rep = self._read_reply_for_seq(up, bo, proto.server_seq)
                        if rep and rep[0] == 1:
                            new_atom = struct.unpack_from(f"{bo}I", rep, 8)[0]
                            if new_atom:
                                self._atom_c2s[old_atom_id] = new_atom
                                self._atom_s2c[new_atom] = old_atom_id
                    atoms_replayed = True

                if steam_game_int > 0 and new_steam_game_atom == 0:
                    old_sg = self._atoms_by_name.get("STEAM_GAME")
                    if old_sg is not None and old_sg in self._atom_c2s:
                        new_steam_game_atom = self._atom_c2s[old_sg]
                    else:
                        sg_b = b"STEAM_GAME"
                        sg_pad = b"\x00" * (_pad4(len(sg_b)) - len(sg_b))
                        sg_words = (8 + len(sg_b) + len(sg_pad)) // 4
                        sg_req = struct.pack(f"{bo}BBHHH", 16, 0, sg_words, len(sg_b), 0) + sg_b + sg_pad
                        _send_all_blocking(up, sg_req)
                        proto.server_seq += 1
                        sg_rep = self._read_reply_for_seq(up, bo, proto.server_seq)
                        if sg_rep and sg_rep[0] == 1:
                            new_steam_game_atom = struct.unpack_from(f"{bo}I", sg_rep, 8)[0]

                # Probe Boot 2's live X11 server `CurrentTime` ONCE (ICCCM Section 2.1 trick:
                # 0-byte ChangeProperty(Append) on a 1x1 InputOnly scratch window -> PropertyNotify
                # carries exact live server ms, guaranteed to arrive before GetInputFocus reply!).
                if (
                    not server_time_probed
                    and old_last_time > 0
                    and proto.new_resource_base
                    and proto.new_root_window
                ):
                    server_time_probed = True
                    tmp_wid = proto.new_resource_base | (proto.new_resource_mask or 0x001FFFFF)
                    # CreateWindow: InputOnly(2), depth=0, visual=0, CWEventMask=PropertyChangeMask(1<<22)
                    vmask, vbytes = _pack_value_list(bo, {11: 1 << 22})
                    cw_req = (
                        struct.pack(
                            f"{bo}BBHIIhhHHHHII",
                            1,
                            0,
                            8 + (len(vbytes) // 4),
                            tmp_wid,
                            proto.new_root_window,
                            0,
                            0,
                            1,
                            1,
                            0,
                            2,
                            0,
                            vmask,
                        )
                        + vbytes
                    )
                    # ChangeProperty(Append=2, WM_NAME=39, STRING=31, fmt=8, len=0)
                    cp_req = struct.pack(f"{bo}BBHIIIB3xI", 18, 2, 6, tmp_wid, 39, 31, 8, 0)
                    dw_req = struct.pack(f"{bo}BBHI", 4, 0, 2, tmp_wid)
                    gif_req = struct.pack(f"{bo}BBH", 43, 0, 1)
                    _send_all_blocking(up, cw_req + cp_req + dw_req + gif_req)
                    proto.server_seq += 4
                    new_srv_t = self._read_reply_capturing_prop_time(up, bo, proto.server_seq, tmp_wid)
                    if new_srv_t > 0:
                        delta = (new_srv_t - old_last_time) & 0xFFFFFFFF
                        if delta >= 0x80000000 or delta < 2000:
                            self._time_offset = (old_last_time + 2000 - new_srv_t) & 0xFFFFFFFF
                        else:
                            self._time_offset = 0
                        self._reconnect_server_time = new_srv_t
                        self._reconnect_mono = time.monotonic()
            except Exception:
                try:
                    up.close()
                except OSError:
                    pass
                continue

            ch = _ProxyChannel(
                channel_id=old_cid,
                client_sock=None,
                upstream_sock=up,
                client_peer_inode=peer_ino,
            )
            opened.append((old_cid, ch, proto, ch_spec))

        if not opened:
            return {}

        by_cid: Dict[int, Tuple[_ProxyChannel, _X11ChannelProto]] = {
            cid: (ch, proto) for cid, ch, proto, _ in opened
        }

        # Phase 2: Replay live X11 resources in dependency order across all channels
        # 2a. Colormaps
        for cm_item in state.get("colormaps") or []:
            cmid, cid, alloc, wid, visual = (int(x) for x in cm_item)
            pair = by_cid.get(cid)
            if pair is None:
                continue
            ch, proto = pair
            bo = "<" if proto.byte_order == "l" else ">"
            assert ch.upstream_sock is not None
            self._colormaps[cmid] = (cid, alloc, wid, visual)
            req = struct.pack(
                f"{bo}BBHIII",
                78,
                alloc & 0xFF,
                4,
                self.map_xid_c2s(cmid),
                self.map_xid_c2s(wid),
                self.map_xid_c2s(visual),
            )
            _send_all_blocking(ch.upstream_sock, req)
            proto.server_seq += 1

        # 2b. Windows (topological: parents before children, preserving creation order!)
        raw_windows = list(state.get("windows") or [])
        raw_windows.sort(key=lambda w: int(w.get("created_order", 0)))
        win_by_id = {int(w["wid"]): w for w in raw_windows}
        replayed_wids: Set[int] = set()
        deferred_win_attrs: List[Tuple[int, int, Dict[int, int]]] = []  # (cid, new_wid, attrs)

        def _replay_window(wspec: Dict[str, Any]) -> None:
            wid = int(wspec["wid"])
            if wid in replayed_wids:
                return
            parent = int(wspec["parent"])
            if parent in win_by_id and parent not in replayed_wids:
                _replay_window(win_by_id[parent])
            replayed_wids.add(wid)

            cid = int(wspec["owner_channel_id"])
            pair = by_cid.get(cid)
            if pair is None:
                return
            ch, proto = pair
            bo = "<" if proto.byte_order == "l" else ">"
            assert ch.upstream_sock is not None

            attrs = {int(k): int(v) for k, v in (wspec.get("attrs") or {}).items()}
            # Strip pixmap/cursor attrs during initial CreateWindow (cursors/pixmaps come after windows)
            init_attrs: Dict[int, int] = {}
            deferred_attrs: Dict[int, int] = {}
            for bit, val in attrs.items():
                if bit in (0, 2, 14):
                    deferred_attrs[bit] = val
                elif bit == 13:
                    init_attrs[bit] = self.map_xid_c2s(val)
                else:
                    init_attrs[bit] = val

            vmask, vbytes = _pack_value_list(bo, init_attrs)
            new_wid = self.map_xid_c2s(wid)
            new_parent = self.map_xid_c2s(parent)
            new_visual = self.map_xid_c2s(int(wspec["visual"]))
            req_words = 8 + (len(vbytes) // 4)
            req = (
                struct.pack(
                    f"{bo}BBHIIhhHHHHII",
                    1,
                    int(wspec["depth"]) & 0xFF,
                    req_words,
                    new_wid,
                    new_parent,
                    int(wspec["x"]),
                    int(wspec["y"]),
                    max(1, int(wspec["width"])),
                    max(1, int(wspec["height"])),
                    int(wspec["border_width"]),
                    int(wspec["wclass"]),
                    new_visual,
                    vmask,
                )
                + vbytes
            )
            _send_all_blocking(ch.upstream_sock, req)
            proto.server_seq += 1
            self._window_remap[wid] = new_wid
            if deferred_attrs:
                deferred_win_attrs.append((cid, new_wid, deferred_attrs))

            # Restore local window state object (in client-space) for future suspends/reboots
            wst = _X11WindowState(
                wid=wid,
                owner_channel_id=cid,
                parent=parent,
                depth=int(wspec["depth"]),
                x=int(wspec["x"]),
                y=int(wspec["y"]),
                width=int(wspec["width"]),
                height=int(wspec["height"]),
                border_width=int(wspec["border_width"]),
                wclass=int(wspec["wclass"]),
                visual=int(wspec["visual"]),
                attrs=attrs,
                mapped=bool(wspec.get("mapped", False)),
                created_order=int(wspec.get("created_order", 0)),
            )

            # Replay ChangeProperty (crucial for STEAM_GAME, WM_NAME, WM_CLASS, _NET_WM_STATE, etc.!)
            replayed_steam_game = False
            for pa_s, pval in (wspec.get("properties") or {}).items():
                pa = int(pa_s)
                if self._atoms_by_id.get(pa) == "STEAM_GAME":
                    replayed_steam_game = True
                ta, fmt, b64_data = int(pval[0]), int(pval[1]), str(pval[2])
                raw_data = base64.b64decode(b64_data)
                wst.properties[pa] = (ta, fmt, raw_data)
                send_data = bytearray(raw_data)
                unit = 1 if fmt == 8 else (2 if fmt == 16 else (4 if fmt == 32 else 0))
                if unit == 0:
                    continue
                if fmt == 32 and ta == _ATOM_ATOM:
                    for i in range(len(send_data) // 4):
                        self._patch_u32(send_data, bo, i * 4, self.map_atom_c2s)
                elif fmt == 32 and ta == _ATOM_WINDOW:
                    for i in range(len(send_data) // 4):
                        self._patch_u32(send_data, bo, i * 4, self.map_xid_c2s)
                pad = b"\x00" * (_pad4(len(send_data)) - len(send_data))
                cnt = len(send_data) // unit
                total_words = (24 + len(send_data) + len(pad)) // 4
                if total_words <= 65535:
                    preq = (
                        struct.pack(
                            f"{bo}BBHIIIB3xI",
                            18,
                            0,  # Replace
                            total_words,
                            new_wid,
                            self.map_atom_c2s(pa),
                            self.map_atom_c2s(ta),
                            fmt & 0xFF,
                            cnt,
                        )
                        + bytes(send_data)
                        + pad
                    )
                    _send_all_blocking(ch.upstream_sock, preq)
                    proto.server_seq += 1

            # Ensure top-level game windows carry STEAM_GAME = CARDINAL(steam_game_id) on cold-boot
            # replay even when STEAM_GAME was stamped out-of-band (gameoverlayrenderer.so stripped).
            if (
                not replayed_steam_game
                and steam_game_int > 0
                and new_steam_game_atom > 0
                and int(wspec["wclass"]) != 2
                and (proto.old_root_window == 0 or parent == proto.old_root_window)
            ):
                sg_req = struct.pack(
                    f"{bo}BBHIIIB3xII",
                    18,
                    0,  # Replace
                    7,  # (24 + 4) / 4
                    new_wid,
                    new_steam_game_atom,
                    6,  # XA_CARDINAL
                    32,
                    1,
                    steam_game_int & 0xFFFFFFFF,
                )
                _send_all_blocking(ch.upstream_sock, sg_req)
                proto.server_seq += 1

            # Replay XISelectEvents on each channel that selected XI2 input on this window
            for xi_cid, xi_b64 in wspec.get("xi_event_masks") or []:
                xi_pair = by_cid.get(int(xi_cid))
                if xi_pair is None:
                    continue
                xch, xproto = xi_pair
                if "XInputExtension" not in xproto.extensions or xch.upstream_sock is None:
                    continue
                xbo = "<" if xproto.byte_order == "l" else ">"
                old_maj = xproto.extensions["XInputExtension"][0]
                new_maj = xproto.ext_major_c2s.get(old_maj, old_maj)
                raw_masks = base64.b64decode(xi_b64)
                wst.xi_event_masks.append((int(xi_cid), raw_masks))
                total_words = (8 + len(raw_masks)) // 4
                xreq = struct.pack(f"{xbo}BBHI", new_maj, 46, total_words, new_wid) + raw_masks
                _send_all_blocking(xch.upstream_sock, xreq)
                xproto.server_seq += 1

            # Replay RandR SelectInput masks
            for rr_cid_s, enable in (wspec.get("rr_masks") or {}).items():
                rr_cid = int(rr_cid_s)
                rr_pair = by_cid.get(rr_cid)
                if rr_pair is None:
                    continue
                rch, rproto = rr_pair
                if "RANDR" not in rproto.extensions or rch.upstream_sock is None:
                    continue
                rbo = "<" if rproto.byte_order == "l" else ">"
                old_maj = rproto.extensions["RANDR"][0]
                new_maj = rproto.ext_major_c2s.get(old_maj, old_maj)
                wst.rr_masks[rr_cid] = int(enable)
                rreq = struct.pack(f"{rbo}BBHIHH", new_maj, 4, 3, new_wid, int(enable) & 0xFFFF, 0)
                _send_all_blocking(rch.upstream_sock, rreq)
                rproto.server_seq += 1

            if wst.mapped and wid not in defer_set:
                mreq = struct.pack(f"{bo}BBHI", 8, 0, 2, new_wid)
                _send_all_blocking(ch.upstream_sock, mreq)
                proto.server_seq += 1

            self._windows[wid] = wst
            self._next_create_order = max(self._next_create_order, wst.created_order + 1)

        for wspec in raw_windows:
            _replay_window(wspec)

        # 2c. Pixmaps
        for pm_item in state.get("pixmaps") or []:
            pid, cid, depth, drawable, w, h = (int(x) for x in pm_item)
            pair = by_cid.get(cid)
            if pair is None:
                continue
            ch, proto = pair
            bo = "<" if proto.byte_order == "l" else ">"
            assert ch.upstream_sock is not None
            self._pixmaps[pid] = (cid, depth, drawable, w, h)
            req = struct.pack(
                f"{bo}BBHIIHH",
                53,
                depth & 0xFF,
                4,
                self.map_xid_c2s(pid),
                self.map_xid_c2s(drawable),
                max(1, w),
                max(1, h),
            )
            _send_all_blocking(ch.upstream_sock, req)
            proto.server_seq += 1

        # 2d. GCs
        for gc_item in state.get("gcs") or []:
            gcid, cid, drawable, raw_vals = int(gc_item[0]), int(gc_item[1]), int(gc_item[2]), gc_item[3]
            pair = by_cid.get(cid)
            if pair is None:
                continue
            ch, proto = pair
            bo = "<" if proto.byte_order == "l" else ">"
            assert ch.upstream_sock is not None
            vals = {int(k): int(v) for k, v in (raw_vals or {}).items()}
            self._gcs[gcid] = (cid, drawable, vals)
            tvals: Dict[int, int] = {}
            for bit, val in vals.items():
                if bit == 14:  # skip font XIDs we didn't open
                    continue
                tvals[bit] = self.map_xid_c2s(val) if bit in _GC_ATTR_XID_BITS else val
            vmask, vbytes = _pack_value_list(bo, tvals)
            req = (
                struct.pack(
                    f"{bo}BBHIII",
                    55,
                    0,
                    4 + (len(vbytes) // 4),
                    self.map_xid_c2s(gcid),
                    self.map_xid_c2s(drawable),
                    vmask,
                )
                + vbytes
            )
            _send_all_blocking(ch.upstream_sock, req)
            proto.server_seq += 1

        # 2e. Cursors
        recreated_cursors: Set[int] = set()
        for cur_item in state.get("cursors") or []:
            curid, cid, op, b64_raw = int(cur_item[0]), int(cur_item[1]), int(cur_item[2]), str(cur_item[3])
            pair = by_cid.get(cid)
            if pair is None:
                continue
            ch, proto = pair
            bo = "<" if proto.byte_order == "l" else ">"
            assert ch.upstream_sock is not None
            raw_pkt = base64.b64decode(b64_raw)
            self._cursors[curid] = (cid, op, raw_pkt)
            if op == 93:  # CreateCursor (uses pixmaps we recreated above)
                buf = bytearray(raw_pkt)
                self._patch_u32(buf, bo, 4, self.map_xid_c2s)
                self._patch_u32(buf, bo, 8, self.map_xid_c2s)
                self._patch_u32(buf, bo, 12, self.map_xid_c2s)
                _send_all_blocking(ch.upstream_sock, bytes(buf))
                proto.server_seq += 1
                recreated_cursors.add(curid)
        self._recreated_cursors = set(recreated_cursors)

        # 2f. Apply deferred window attributes (background/border pixmap & cursor) now that pixmaps/cursors exist
        for cid, new_wid, dattrs in deferred_win_attrs:
            pair = by_cid.get(cid)
            if pair is None:
                continue
            ch, proto = pair
            if ch.upstream_sock is None:
                continue
            bo = "<" if proto.byte_order == "l" else ">"
            mapped_attrs: Dict[int, int] = {}
            for bit, val in dattrs.items():
                if bit == 14 and val > 1 and val not in recreated_cursors:
                    continue
                if bit in (0, 2) and val > 1 and val not in self._pixmaps:
                    continue
                mapped_attrs[bit] = self.map_xid_c2s(val)
            if mapped_attrs:
                vmask, vbytes = _pack_value_list(bo, mapped_attrs)
                creq = struct.pack(f"{bo}BBHII", 2, 0, 3 + (len(vbytes) // 4), new_wid, vmask) + vbytes
                _send_all_blocking(ch.upstream_sock, creq)
                proto.server_seq += 1

        # Phase 3: Sync every channel with GetInputFocus (op 43), drain replay noise, compute seq_delta!
        max_cid = 0
        with self._lock:
            for cid, ch, proto, ch_spec in opened:
                assert ch.upstream_sock is not None
                bo = "<" if proto.byte_order == "l" else ">"
                _send_all_blocking(ch.upstream_sock, struct.pack(f"{bo}BBH", 43, 0, 1))
                proto.server_seq += 1
                self._read_reply_for_seq(ch.upstream_sock, bo, proto.server_seq)

                ch.upstream_sock.setblocking(False)
                proto.seq_delta = (proto.client_seq - proto.server_seq) & 0xFFFF
                # Re-queue any X11 Reply/Error that had arrived on Boot 1 while paused!
                for br_b64 in ch_spec.get("buffered_u2c_replies") or []:
                    try:
                        ch.buffered_from_upstream.append((base64.b64decode(str(br_b64)), []))
                    except (ValueError, TypeError):
                        pass
                proto.paused_u2c_replies.clear()
                self._channels[cid] = ch
                self._protos[cid] = proto
                max_cid = max(max_cid, cid)

            self._next_channel_id = max(self._next_channel_id, max_cid + 1)
            self._paused = True
            self._connected_event.set()

        self._wake()
        return dict(self._window_remap)

    def _read_reply_capturing_prop_time(
        self, sock: socket.socket, bo: str, target_seq: int, target_wid: int
    ) -> int:
        """Read X11 messages up to `target_seq` reply, returning PropertyNotify timestamp for `target_wid`."""
        tseq16 = target_seq & 0xFFFF
        captured_t = 0
        for _ in range(256):
            msg = _read_one_x11_server_msg(sock, bo, timeout=3.0)
            raw_type = msg[0]
            mtype = raw_type & 0x7F
            if mtype == 28 and len(msg) >= 16:  # PropertyNotify
                wid = struct.unpack_from(f"{bo}I", msg, 4)[0]
                if wid == target_wid:
                    captured_t = struct.unpack_from(f"{bo}I", msg, 12)[0]
            if raw_type in (0, 1):
                mseq = struct.unpack_from(f"{bo}H", msg, 2)[0]
                if mseq == tseq16:
                    break
        return captured_t

    def _read_reply_for_seq(self, sock: socket.socket, bo: str, target_seq: int) -> Optional[bytes]:
        """Read X11 server messages until the Reply or Error for `target_seq` arrives."""
        tseq16 = target_seq & 0xFFFF
        for _ in range(256):
            msg = _read_one_x11_server_msg(sock, bo, timeout=3.0)
            mtype = msg[0]
            if mtype in (0, 1):
                mseq = struct.unpack_from(f"{bo}H", msg, 2)[0]
                if mseq == tseq16:
                    return msg
        return None
