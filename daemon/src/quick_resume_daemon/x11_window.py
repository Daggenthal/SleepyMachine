"""Pure-stdlib ctypes X11 window visibility controller (hide on suspend, show on resume).

Why this exists:
  When a game is checkpointed via CRIU through our stateful X11 proxy, the proxy
  intentionally keeps the upstream Xwayland/X11 connection open so window IDs,
  GLX/Vulkan surfaces, and protocol sequence numbers survive across suspend.
  Without explicitly withdrawing the window, the frozen game window would remain
  visible on screen while the game process is gone.

  Calling `hide_windows()` (XWithdrawWindow) immediately removes the window from
  the screen and taskbar/Alt-Tab switcher as if closed; calling `show_windows()`
  (XMapRaised + _NET_ACTIVE_WINDOW) pops it right back after CRIU restore + THAW!
"""

from __future__ import annotations

import base64
import ctypes
import os
import struct
import zlib
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Set


class _XClientMessageData(ctypes.Union):
    _fields_ = [
        ("b", ctypes.c_char * 20),
        ("s", ctypes.c_short * 10),
        ("l", ctypes.c_long * 5),
    ]


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", _XClientMessageData),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xclient", _XClientMessageEvent),
        ("pad", ctypes.c_long * 24),
    ]


_CLIENT_MESSAGE = 33
_SUBSTRUCTURE_REDIRECT_MASK = 1 << 20
_SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
_XA_ATOM = 4
_XA_CARDINAL = 6
_XA_WINDOW = 33
_PROP_MODE_REPLACE = 0

# Remember each withdrawn window's EWMH _NET_WM_STATE atoms (e.g. _NET_WM_STATE_FULLSCREEN)
# so show_windows() restores them BEFORE XMapRaised — preventing KWin/Gamescope from briefly
# mapping a fullscreen game at non-fullscreen dimensions (e.g. 3840x2088) and triggering
# redundant Unity/DXVK swapchain + render-target reallocations!
_SAVED_WM_STATES: Dict[int, List[int]] = {}


def _collect_tree_pids(root_pid: int, include_ns_pids: bool = True) -> Set[int]:
    children: Dict[int, List[int]] = {}
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return {root_pid}
    for entry in entries:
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
    seen: Set[int] = set()
    q: Deque[int] = deque([root_pid])
    while q:
        cur = q.popleft()
        if cur not in seen:
            seen.add(cur)
            q.extend(children.get(cur, ()))

    if include_ns_pids:
        ns_pids: Set[int] = set()
        for hpid in list(seen):
            try:
                status_text = (proc / str(hpid) / "status").read_text(encoding="utf-8", errors="ignore")
                for line in status_text.splitlines():
                    if line.startswith("NSpid:"):
                        for tok in line.split()[1:]:
                            if tok.isdigit():
                                val = int(tok)
                                # Skip ns PID 1 (init) to avoid colliding with host PID 1
                                if val > 1:
                                    ns_pids.add(val)
                        break
            except OSError:
                continue
        seen.update(ns_pids)
    return seen


def get_window_pid(
    win_id: int,
    display: str = ":0",
    xauthority: Optional[str] = None,
) -> Optional[int]:
    """Return the EWMH `_NET_WM_PID` property of `win_id`, or None if unset."""
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return None
    try:
        atom_wm_pid = x11.lib.XInternAtom(dpy, b"_NET_WM_PID", 0)
        vals = _get_ulong_property(x11, dpy, win_id, atom_wm_pid, _XA_CARDINAL)
        return int(vals[0]) if vals else None
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_char_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
    ]


_ZPIXMAP = 2
_ALL_PLANES = 0xFFFFFFFF


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


_IS_UNMAPPED = 0
_INPUT_ONLY = 2


class _XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


_XErrorHandlerFunc = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_XErrorEvent))


class _LibX11:
    def __init__(self) -> None:
        lib = ctypes.CDLL("libX11.so.6")
        self.lib = lib
        self.last_error_code: int = 0
        self.last_request_code: int = 0

        lib.XSetErrorHandler.argtypes = [_XErrorHandlerFunc]
        lib.XSetErrorHandler.restype = ctypes.c_void_p

        # Install a non-fatal X11 error handler so stale/destroyed window IDs (BadWindow)
        # during rollback or cleanup NEVER cause libX11 to call exit(1) and kill the session server!
        def _on_x_error(_dpy: ctypes.c_void_p, err_ptr: Any) -> int:
            try:
                if err_ptr:
                    self.last_error_code = int(err_ptr.contents.error_code)
                    self.last_request_code = int(err_ptr.contents.request_code)
            except Exception:
                pass
            return 0

        self._error_handler = _XErrorHandlerFunc(_on_x_error)
        lib.XSetErrorHandler(self._error_handler)

        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ctypes.c_void_p

        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.restype = ctypes.c_int

        lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
        lib.XDefaultScreen.restype = ctypes.c_int

        lib.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XRootWindow.restype = ctypes.c_ulong

        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XInternAtom.restype = ctypes.c_ulong

        lib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.XGetWindowProperty.restype = ctypes.c_int

        lib.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.XChangeProperty.restype = ctypes.c_int

        lib.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        lib.XQueryTree.restype = ctypes.c_int

        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XFree.restype = ctypes.c_int

        lib.XWithdrawWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        lib.XWithdrawWindow.restype = ctypes.c_int

        lib.XUnmapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XUnmapWindow.restype = ctypes.c_int

        lib.XMapRaised.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XMapRaised.restype = ctypes.c_int

        lib.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        lib.XSetInputFocus.restype = ctypes.c_int

        lib.XGetAtomName.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XGetAtomName.restype = ctypes.c_void_p

        lib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.POINTER(_XEvent),
        ]
        lib.XSendEvent.restype = ctypes.c_int

        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XFlush.restype = ctypes.c_int

        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XSync.restype = ctypes.c_int

        lib.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_XWindowAttributes),
        ]
        lib.XGetWindowAttributes.restype = ctypes.c_int

        lib.XGetImage.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_int,
        ]
        lib.XGetImage.restype = ctypes.POINTER(_XImage)

        lib.XDestroyImage = None
        try:
            lib.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
            lib.XDestroyImage.restype = ctypes.c_int
        except AttributeError:
            pass


_X11_SINGLETON: Optional[_LibX11] = None


def _get_x11() -> Optional[_LibX11]:
    global _X11_SINGLETON
    if _X11_SINGLETON is None:
        try:
            _X11_SINGLETON = _LibX11()
        except OSError:
            return None
    return _X11_SINGLETON


def _get_ulong_property(x11: _LibX11, dpy: ctypes.c_void_p, win: int, atom: int, req_type: int) -> List[int]:
    actual_type = ctypes.c_ulong(0)
    actual_fmt = ctypes.c_int(0)
    nitems = ctypes.c_ulong(0)
    bytes_after = ctypes.c_ulong(0)
    prop_ptr = ctypes.c_void_p(0)

    rc = x11.lib.XGetWindowProperty(
        dpy,
        win,
        atom,
        0,
        4096,
        0,
        req_type,
        ctypes.byref(actual_type),
        ctypes.byref(actual_fmt),
        ctypes.byref(nitems),
        ctypes.byref(bytes_after),
        ctypes.byref(prop_ptr),
    )
    if rc != 0 or not prop_ptr.value:
        return []
    try:
        if actual_fmt.value != 32 or nitems.value == 0:
            return []
        arr = ctypes.cast(prop_ptr, ctypes.POINTER(ctypes.c_ulong))
        return [int(arr[i]) for i in range(nitems.value)]
    finally:
        x11.lib.XFree(prop_ptr)


def _open_display(display: str, xauthority: Optional[str] = None) -> tuple[Optional[_LibX11], Optional[ctypes.c_void_p], Optional[str]]:
    x11 = _get_x11()
    if x11 is None:
        return None, None, None
    old_xauth = os.environ.get("XAUTHORITY")
    if xauthority:
        os.environ["XAUTHORITY"] = xauthority
    dpy = x11.lib.XOpenDisplay(display.encode("utf-8"))
    if not dpy:
        if xauthority:
            if old_xauth is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = old_xauth
        return x11, None, old_xauth
    return x11, dpy, old_xauth


def _close_display(x11: _LibX11, dpy: ctypes.c_void_p, xauthority: Optional[str], old_xauth: Optional[str]) -> None:
    try:
        x11.lib.XCloseDisplay(dpy)
    finally:
        if xauthority:
            if old_xauth is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = old_xauth


def list_client_windows(
    display: str = ":0",
    xauthority: Optional[str] = None,
) -> List[int]:
    """Return all top-level EWMH `_NET_CLIENT_LIST` window IDs on `display`."""
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return []
    try:
        screen = x11.lib.XDefaultScreen(dpy)
        root = x11.lib.XRootWindow(dpy, screen)
        atom_client_list = x11.lib.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
        return _get_ulong_property(x11, dpy, root, atom_client_list, _XA_WINDOW)
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


def _get_window_attrs(x11: _LibX11, dpy: ctypes.c_void_p, win: int) -> Optional[_XWindowAttributes]:
    attrs = _XWindowAttributes()
    x11.last_error_code = 0
    ok = x11.lib.XGetWindowAttributes(dpy, int(win), ctypes.byref(attrs))
    if not ok or x11.last_error_code != 0:
        return None
    return attrs


def _is_visible_game_window(x11: _LibX11, dpy: ctypes.c_void_p, win: int, *, require_mapped: bool = True) -> bool:
    attrs = _get_window_attrs(x11, dpy, win)
    if attrs is None:
        return False
    if attrs.c_class == _INPUT_ONLY:
        return False
    if require_mapped and attrs.map_state == _IS_UNMAPPED:
        return False
    # Filter out 1x1 Wine/Proton hidden message/IME/dummy helper windows
    if attrs.width <= 1 and attrs.height <= 1:
        return False
    return True


def _dedupe_win_ids(window_ids: Sequence[int]) -> List[int]:
    out: List[int] = []
    seen: Set[int] = set()
    for w in window_ids:
        wid = int(w)
        if wid > 0 and wid not in seen:
            seen.add(wid)
            out.append(wid)
    return out


def find_windows_for_pid(
    pid: int,
    display: str = ":0",
    xauthority: Optional[str] = None,
    extra_pids: Optional[Sequence[int]] = None,
    only_mapped: bool = True,
) -> List[int]:
    """Return deduplicated live top-level X11 window IDs matching `pid` (filtering unmapped/dummy windows)."""
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return []
    try:
        target_pids = _collect_tree_pids(pid)
        if extra_pids:
            target_pids.update(int(x) for x in extra_pids if int(x) > 0)
        screen = x11.lib.XDefaultScreen(dpy)
        root = x11.lib.XRootWindow(dpy, screen)
        atom_client_list = x11.lib.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
        atom_wm_pid = x11.lib.XInternAtom(dpy, b"_NET_WM_PID", 0)

        candidates = _get_ulong_property(x11, dpy, root, atom_client_list, _XA_WINDOW)
        matches: List[int] = []
        seen: Set[int] = set()

        def _check_win(win: int) -> None:
            if win in seen:
                return
            seen.add(win)
            vals = _get_ulong_property(x11, dpy, win, atom_wm_pid, _XA_CARDINAL)
            if vals and vals[0] in target_pids:
                if _is_visible_game_window(x11, dpy, win, require_mapped=only_mapped):
                    matches.append(win)

        for win in candidates:
            _check_win(win)

        if not matches:
            # Fallback: walk root children (depth 2) for override-redirect or pre-EWMH windows
            queue: Deque[tuple[int, int]] = deque([(root, 0)])
            while queue:
                cur, depth = queue.popleft()
                if depth > 2:
                    continue
                root_ret = ctypes.c_ulong(0)
                parent_ret = ctypes.c_ulong(0)
                children_ptr = ctypes.POINTER(ctypes.c_ulong)()
                nchildren = ctypes.c_uint(0)
                if not x11.lib.XQueryTree(
                    dpy, cur, ctypes.byref(root_ret), ctypes.byref(parent_ret),
                    ctypes.byref(children_ptr), ctypes.byref(nchildren),
                ):
                    continue
                try:
                    for i in range(nchildren.value):
                        child = int(children_ptr[i])
                        _check_win(child)
                        if depth < 2:
                            queue.append((child, depth + 1))
                finally:
                    if children_ptr:
                        x11.lib.XFree(children_ptr)

        return _dedupe_win_ids(matches)
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


def _read_atom_list_property(x11: _LibX11, dpy: int, win: int, prop_atom: int) -> List[int]:
    actual_type = ctypes.c_ulong(0)
    actual_format = ctypes.c_int(0)
    nitems = ctypes.c_ulong(0)
    bytes_after = ctypes.c_ulong(0)
    prop_ptr = ctypes.c_void_p(0)
    status = x11.lib.XGetWindowProperty(
        dpy,
        win,
        prop_atom,
        0,
        64,
        0,
        _XA_ATOM,
        ctypes.byref(actual_type),
        ctypes.byref(actual_format),
        ctypes.byref(nitems),
        ctypes.byref(bytes_after),
        ctypes.byref(prop_ptr),
    )
    if status != 0 or not prop_ptr.value or nitems.value == 0:
        if prop_ptr.value:
            x11.lib.XFree(prop_ptr)
        return []
    try:
        arr = ctypes.cast(prop_ptr, ctypes.POINTER(ctypes.c_ulong))
        return [int(arr[i]) for i in range(nitems.value)]
    finally:
        x11.lib.XFree(prop_ptr)


def hide_windows(
    window_ids: Sequence[int],
    display: str = ":0",
    xauthority: Optional[str] = None,
) -> int:
    """Withdraw live mapped X11 windows so they immediately vanish from screen & taskbar/Alt-Tab."""
    deduped = _dedupe_win_ids(window_ids)
    if not deduped:
        return 0
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return 0
    try:
        screen = x11.lib.XDefaultScreen(dpy)
        atom_wm_state = x11.lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        count = 0
        for win_id in deduped:
            if not _is_visible_game_window(x11, dpy, win_id, require_mapped=True):
                _SAVED_WM_STATES.pop(win_id, None)
                continue
            saved_atoms = _read_atom_list_property(x11, dpy, win_id, atom_wm_state)
            if saved_atoms:
                _SAVED_WM_STATES[win_id] = saved_atoms
            x11.lib.XWithdrawWindow(dpy, win_id, screen)
            x11.lib.XUnmapWindow(dpy, win_id)
            count += 1
        # Prune any stale _SAVED_WM_STATES entries for destroyed windows
        for stale_wid in list(_SAVED_WM_STATES.keys()):
            if _get_window_attrs(x11, dpy, stale_wid) is None:
                _SAVED_WM_STATES.pop(stale_wid, None)
        x11.lib.XSync(dpy, 0)
        return count
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


def _encode_rgb_png(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Zero-dependency pure-stdlib PNG encoder for small RGB thumbnails."""
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    stride = width * 3
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        row_start = y * stride
        raw_rows.extend(rgb_bytes[row_start : row_start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _mask_shift(mask: int) -> int:
    if mask == 0:
        return 0
    shift = 0
    while (mask & 1) == 0:
        mask >>= 1
        shift += 1
    return shift


def capture_window_thumbnail(
    window_ids: Sequence[int],
    dest_path: Path,
    display: str = ":0",
    xauthority: Optional[str] = None,
    max_width: int = 320,
) -> Optional[Path]:
    """Capture a crisp downsampled last-frame thumbnail (JPEG if Pillow available, else PNG) before FREEZE.

    Never raises; returns the saved thumbnail Path on success or None if unavailable.
    """
    dest = Path(dest_path)
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return None
    img_ptr = None
    try:
        target_win = 0
        target_w = 0
        target_h = 0
        best_area = 0
        for wid in _dedupe_win_ids(window_ids):
            attrs = _get_window_attrs(x11, dpy, wid)
            if attrs is None or attrs.c_class == _INPUT_ONLY or attrs.map_state == _IS_UNMAPPED:
                continue
            area = attrs.width * attrs.height
            if attrs.width >= 64 and attrs.height >= 64 and area > best_area:
                best_area = area
                target_win = wid
                target_w = attrs.width
                target_h = attrs.height
        if target_win == 0:
            # Fallback to root window if specific game window attributes weren't readable
            screen = x11.lib.XDefaultScreen(dpy)
            root = x11.lib.XRootWindow(dpy, screen)
            attrs = _get_window_attrs(x11, dpy, root)
            if attrs is None or attrs.width < 64 or attrs.height < 64:
                return None
            target_win = root
            target_w = attrs.width
            target_h = attrs.height

        x11.last_error_code = 0
        img_ptr = x11.lib.XGetImage(
            dpy, target_win, 0, 0, int(target_w), int(target_h), _ALL_PLANES, _ZPIXMAP
        )
        if not img_ptr or x11.last_error_code != 0:
            return None

        img = img_ptr.contents
        bpp = int(img.bits_per_pixel)
        if bpp not in (24, 32) or img.width <= 0 or img.height <= 0 or not img.data:
            return None

        src_w = int(img.width)
        src_h = int(img.height)
        bpl = int(img.bytes_per_line)
        bytes_per_px = bpp // 8
        total_bytes = bpl * src_h
        raw = ctypes.string_at(img.data, total_bytes)

        out_w = min(max_width, src_w)
        out_h = max(1, int(round(src_h * (out_w / float(src_w)))))

        r_mask = int(img.red_mask) or 0xFF0000
        g_mask = int(img.green_mask) or 0x00FF00
        b_mask = int(img.blue_mask) or 0x0000FF
        r_sh = _mask_shift(r_mask)
        g_sh = _mask_shift(g_mask)
        b_sh = _mask_shift(b_mask)

        rgb = bytearray(out_w * out_h * 3)
        dst_idx = 0
        # Nearest-neighbor downsample with direct slice lookup (fast: ~5-12ms for 320x180)
        x_offsets = [int((x * src_w) / out_w) * bytes_per_px for x in range(out_w)]
        is_bgra32 = (bpp == 32 and r_mask == 0xFF0000 and g_mask == 0x00FF00 and b_mask == 0x0000FF)
        for y in range(out_h):
            sy = int((y * src_h) / out_h)
            row_off = sy * bpl
            if is_bgra32:
                for xo in x_offsets:
                    p = row_off + xo
                    rgb[dst_idx] = raw[p + 2]
                    rgb[dst_idx + 1] = raw[p + 1]
                    rgb[dst_idx + 2] = raw[p]
                    dst_idx += 3
            else:
                for xo in x_offsets:
                    p = row_off + xo
                    px = int.from_bytes(raw[p : p + bytes_per_px], "little")
                    rgb[dst_idx] = (px & r_mask) >> r_sh
                    rgb[dst_idx + 1] = (px & g_mask) >> g_sh
                    rgb[dst_idx + 2] = (px & b_mask) >> b_sh
                    dst_idx += 3

        dest.parent.mkdir(parents=True, exist_ok=True)
        # Prefer compact JPEG if Pillow is installed, otherwise pure-stdlib PNG
        try:
            from PIL import Image  # type: ignore

            pil_img = Image.frombytes("RGB", (out_w, out_h), bytes(rgb))
            jpg_dest = dest.with_suffix(".jpg")
            pil_img.save(jpg_dest, format="JPEG", quality=80, optimize=True)
            return jpg_dest
        except Exception:
            png_dest = dest.with_suffix(".png")
            png_dest.write_bytes(_encode_rgb_png(out_w, out_h, bytes(rgb)))
            return png_dest
    except Exception:
        return None
    finally:
        if img_ptr:
            try:
                if x11.lib.XDestroyImage is not None:
                    x11.lib.XDestroyImage(img_ptr)
                else:
                    x11.lib.XFree(img_ptr)
            except Exception:
                pass
        _close_display(x11, dpy, xauthority, old_xauth)


def thumbnail_to_data_url(thumb_path: Optional[Path], max_bytes: int = 160 * 1024) -> str:
    """Encode a saved thumbnail file as a `data:image/...;base64,...` URI for Decky QAM cards."""
    if not thumb_path:
        return ""
    p = Path(thumb_path)
    if not p.is_file():
        return ""
    try:
        data = p.read_bytes()
        if not data or len(data) > max_bytes:
            return ""
        mime = "image/jpeg" if p.suffix.lower() in (".jpg", ".jpeg") else "image/png"
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except OSError:
        return ""


def get_window_wm_state_names(
    window_ids: Sequence[int],
    display: str = ":0",
    xauthority: Optional[str] = None,
) -> Dict[int, List[str]]:
    """Return `{win_id: ['_NET_WM_STATE_FULLSCREEN', ...]}` by atom name (safe across reboots)."""
    deduped = _dedupe_win_ids(window_ids)
    if not deduped:
        return {}
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return {}
    out: Dict[int, List[str]] = {}
    try:
        atom_wm_state = x11.lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        for win_id in deduped:
            atoms = _read_atom_list_property(x11, dpy, win_id, atom_wm_state)
            names: List[str] = []
            for a in atoms:
                ptr = x11.lib.XGetAtomName(dpy, int(a))
                if ptr:
                    try:
                        s = ctypes.c_char_p(ptr).value
                        if s:
                            names.append(s.decode("latin1", errors="ignore"))
                    finally:
                        x11.lib.XFree(ptr)
            if names:
                out[win_id] = names
        return out
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


def show_windows(
    window_ids: Sequence[int],
    display: str = ":0",
    xauthority: Optional[str] = None,
    wm_state_names: Optional[Dict[int, Sequence[str]]] = None,
    force_input_focus: bool = False,
) -> int:
    """Re-map and raise live X11 windows (preserving _NET_WM_STATE_FULLSCREEN) and request EWMH focus."""
    deduped = _dedupe_win_ids(window_ids)
    if not deduped:
        return 0
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return 0
    try:
        screen = x11.lib.XDefaultScreen(dpy)
        root = x11.lib.XRootWindow(dpy, screen)
        atom_active = x11.lib.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
        atom_wm_state = x11.lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        atom_fullscreen = x11.lib.XInternAtom(dpy, b"_NET_WM_STATE_FULLSCREEN", 0)
        count = 0
        primary_win = 0
        primary_area = -1
        for win_id in deduped:
            attrs = _get_window_attrs(x11, dpy, win_id)
            if attrs is None or attrs.c_class == _INPUT_ONLY or (attrs.width <= 1 and attrs.height <= 1):
                _SAVED_WM_STATES.pop(win_id, None)
                continue
            saved_atoms = _SAVED_WM_STATES.pop(win_id, [])
            if not saved_atoms and wm_state_names and win_id in wm_state_names:
                saved_atoms = [
                    int(x11.lib.XInternAtom(dpy, str(nm).encode("latin1"), 0))
                    for nm in wm_state_names[win_id]
                    if nm
                ]
            if saved_atoms:
                arr = (ctypes.c_ulong * len(saved_atoms))(*saved_atoms)
                x11.lib.XChangeProperty(
                    dpy,
                    win_id,
                    atom_wm_state,
                    _XA_ATOM,
                    32,
                    _PROP_MODE_REPLACE,
                    ctypes.byref(arr),
                    len(saved_atoms),
                )
            x11.lib.XMapRaised(dpy, win_id)
            if atom_fullscreen in saved_atoms:
                fs_ev = _XEvent()
                fs_ev.xclient.type = _CLIENT_MESSAGE
                fs_ev.xclient.send_event = 1
                fs_ev.xclient.display = dpy
                fs_ev.xclient.window = win_id
                fs_ev.xclient.message_type = atom_wm_state
                fs_ev.xclient.format = 32
                fs_ev.xclient.data.l[0] = 1  # _NET_WM_STATE_ADD
                fs_ev.xclient.data.l[1] = int(atom_fullscreen)
                fs_ev.xclient.data.l[2] = 0
                fs_ev.xclient.data.l[3] = 1  # source indication: normal app
                x11.lib.XSendEvent(
                    dpy,
                    root,
                    0,
                    _SUBSTRUCTURE_REDIRECT_MASK | _SUBSTRUCTURE_NOTIFY_MASK,
                    ctypes.byref(fs_ev),
                )
            area = int(attrs.width) * int(attrs.height)
            if area > primary_area:
                primary_area = area
                primary_win = win_id
            count += 1

        # Focus ONLY the primary (largest) game window so auxiliary Wine windows never steal focus!
        if primary_win:
            ev = _XEvent()
            ev.xclient.type = _CLIENT_MESSAGE
            ev.xclient.send_event = 1
            ev.xclient.display = dpy
            ev.xclient.window = primary_win
            ev.xclient.message_type = atom_active
            ev.xclient.format = 32
            ev.xclient.data.l[0] = 1  # source indication: normal app
            ev.xclient.data.l[1] = 0  # CurrentTime
            ev.xclient.data.l[2] = 0
            x11.lib.XSendEvent(
                dpy,
                root,
                0,
                _SUBSTRUCTURE_REDIRECT_MASK | _SUBSTRUCTURE_NOTIFY_MASK,
                ctypes.byref(ev),
            )
            if force_input_focus:
                # On cold-boot resume onto a fresh Xwayland/Gamescope server, explicitly deliver
                # XSetInputFocus (RevertToParent=2, CurrentTime=0) to the primary game window
                # AFTER mapping so Wine/Unity receives FocusIn -> WM_ACTIVATE(WA_ACTIVE)!
                x11.lib.XSetInputFocus(dpy, primary_win, 2, 0)
        x11.lib.XSync(dpy, 0)
        return count
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


def _encode_rgb_png(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Zero-dependency pure-stdlib PNG encoder for small RGB thumbnails."""
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    stride = width * 3
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        row_start = y * stride
        raw_rows.extend(rgb_bytes[row_start : row_start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _mask_shift(mask: int) -> int:
    if mask == 0:
        return 0
    shift = 0
    while (mask & 1) == 0:
        mask >>= 1
        shift += 1
    return shift


def capture_window_thumbnail(
    window_ids: Sequence[int],
    dest_path: Path,
    display: str = ":0",
    xauthority: Optional[str] = None,
    max_width: int = 320,
) -> Optional[Path]:
    """Capture a crisp downsampled last-frame thumbnail (JPEG if Pillow available, else PNG) before FREEZE.

    Never raises; returns the saved thumbnail Path on success or None if unavailable.
    """
    dest = Path(dest_path)
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return None
    img_ptr = None
    try:
        target_win = 0
        target_w = 0
        target_h = 0
        best_area = 0
        for wid in _dedupe_win_ids(window_ids):
            attrs = _get_window_attrs(x11, dpy, wid)
            if attrs is None or attrs.c_class == _INPUT_ONLY or attrs.map_state == _IS_UNMAPPED:
                continue
            area = attrs.width * attrs.height
            if attrs.width >= 64 and attrs.height >= 64 and area > best_area:
                best_area = area
                target_win = wid
                target_w = attrs.width
                target_h = attrs.height
        if target_win == 0:
            # Fallback to root window if specific game window attributes weren't readable
            screen = x11.lib.XDefaultScreen(dpy)
            root = x11.lib.XRootWindow(dpy, screen)
            attrs = _get_window_attrs(x11, dpy, root)
            if attrs is None or attrs.width < 64 or attrs.height < 64:
                return None
            target_win = root
            target_w = attrs.width
            target_h = attrs.height

        x11.last_error_code = 0
        img_ptr = x11.lib.XGetImage(
            dpy, target_win, 0, 0, int(target_w), int(target_h), _ALL_PLANES, _ZPIXMAP
        )
        if not img_ptr or x11.last_error_code != 0:
            return None

        img = img_ptr.contents
        bpp = int(img.bits_per_pixel)
        if bpp not in (24, 32) or img.width <= 0 or img.height <= 0 or not img.data:
            return None

        src_w = int(img.width)
        src_h = int(img.height)
        bpl = int(img.bytes_per_line)
        bytes_per_px = bpp // 8
        total_bytes = bpl * src_h
        raw = ctypes.string_at(img.data, total_bytes)

        out_w = min(max_width, src_w)
        out_h = max(1, int(round(src_h * (out_w / float(src_w)))))

        r_mask = int(img.red_mask) or 0xFF0000
        g_mask = int(img.green_mask) or 0x00FF00
        b_mask = int(img.blue_mask) or 0x0000FF
        r_sh = _mask_shift(r_mask)
        g_sh = _mask_shift(g_mask)
        b_sh = _mask_shift(b_mask)

        rgb = bytearray(out_w * out_h * 3)
        dst_idx = 0
        # Nearest-neighbor downsample with direct slice lookup (fast: ~5-12ms for 320x180)
        x_offsets = [int((x * src_w) / out_w) * bytes_per_px for x in range(out_w)]
        is_bgra32 = (bpp == 32 and r_mask == 0xFF0000 and g_mask == 0x00FF00 and b_mask == 0x0000FF)
        for y in range(out_h):
            sy = int((y * src_h) / out_h)
            row_off = sy * bpl
            if is_bgra32:
                for xo in x_offsets:
                    p = row_off + xo
                    rgb[dst_idx] = raw[p + 2]
                    rgb[dst_idx + 1] = raw[p + 1]
                    rgb[dst_idx + 2] = raw[p]
                    dst_idx += 3
            else:
                for xo in x_offsets:
                    p = row_off + xo
                    px = int.from_bytes(raw[p : p + bytes_per_px], "little")
                    rgb[dst_idx] = (px & r_mask) >> r_sh
                    rgb[dst_idx + 1] = (px & g_mask) >> g_sh
                    rgb[dst_idx + 2] = (px & b_mask) >> b_sh
                    dst_idx += 3

        dest.parent.mkdir(parents=True, exist_ok=True)
        # Prefer compact JPEG if Pillow is installed, otherwise pure-stdlib PNG
        try:
            from PIL import Image  # type: ignore

            pil_img = Image.frombytes("RGB", (out_w, out_h), bytes(rgb))
            jpg_dest = dest.with_suffix(".jpg")
            pil_img.save(jpg_dest, format="JPEG", quality=80, optimize=True)
            return jpg_dest
        except Exception:
            png_dest = dest.with_suffix(".png")
            png_dest.write_bytes(_encode_rgb_png(out_w, out_h, bytes(rgb)))
            return png_dest
    except Exception:
        return None
    finally:
        if img_ptr:
            try:
                if x11.lib.XDestroyImage is not None:
                    x11.lib.XDestroyImage(img_ptr)
                else:
                    x11.lib.XFree(img_ptr)
            except Exception:
                pass
        _close_display(x11, dpy, xauthority, old_xauth)


def thumbnail_to_data_url(thumb_path: Optional[Path], max_bytes: int = 160 * 1024) -> str:
    """Encode a saved thumbnail file as a `data:image/...;base64,...` URI for Decky QAM cards."""
    if not thumb_path:
        return ""
    p = Path(thumb_path)
    if not p.is_file():
        return ""
    try:
        data = p.read_bytes()
        if not data or len(data) > max_bytes:
            return ""
        mime = "image/jpeg" if p.suffix.lower() in (".jpg", ".jpeg") else "image/png"
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except OSError:
        return ""
