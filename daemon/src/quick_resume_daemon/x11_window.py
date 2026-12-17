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

import ctypes
import os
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


def find_windows_for_pid(
    pid: int,
    display: str = ":0",
    xauthority: Optional[str] = None,
    extra_pids: Optional[Sequence[int]] = None,
) -> List[int]:
    """Return top-level X11 window IDs whose `_NET_WM_PID` matches `pid` (or a child/ns PID)."""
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

        return matches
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
    """Withdraw X11 windows so they immediately vanish from screen & taskbar/Alt-Tab."""
    if not window_ids:
        return 0
    x11, dpy, old_xauth = _open_display(display, xauthority)
    if x11 is None or not dpy:
        return 0
    try:
        screen = x11.lib.XDefaultScreen(dpy)
        atom_wm_state = x11.lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        count = 0
        for win in window_ids:
            win_id = int(win)
            saved_atoms = _read_atom_list_property(x11, dpy, win_id, atom_wm_state)
            if saved_atoms:
                _SAVED_WM_STATES[win_id] = saved_atoms
            x11.lib.XWithdrawWindow(dpy, win_id, screen)
            x11.lib.XUnmapWindow(dpy, win_id)
            count += 1
        x11.lib.XSync(dpy, 0)
        return count
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)


def show_windows(
    window_ids: Sequence[int],
    display: str = ":0",
    xauthority: Optional[str] = None,
) -> int:
    """Re-map and raise X11 windows (preserving _NET_WM_STATE_FULLSCREEN) and request EWMH focus."""
    if not window_ids:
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
        for win in window_ids:
            win_id = int(win)
            saved_atoms = _SAVED_WM_STATES.pop(win_id, [])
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
            ev = _XEvent()
            ev.xclient.type = _CLIENT_MESSAGE
            ev.xclient.send_event = 1
            ev.xclient.display = dpy
            ev.xclient.window = win_id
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
            count += 1
        x11.lib.XSync(dpy, 0)
        return count
    finally:
        _close_display(x11, dpy, xauthority, old_xauth)
