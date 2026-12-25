"""Local JSON-RPC session server & client for externally launched SleepyMachine sessions.

Allows games launched directly from Steam via `sleepymachine-wrap %command%`
(preserving Steam Overlay, Steam Input, Steam Game Recording, and Proton) to be
auto-discovered and controlled (SUSPEND / RESUME / STATUS / TERMINATE) from both
the Desktop Tester and the Decky Loader QAM plugin.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from .criu_session import CriuGameSession, is_pid_alive
from .snapshot_store import SnapshotStore
from .storage_manager import inspect_storage

SESSION_SOCK_DIR = Path("/tmp/sleepymachine-sessions")


def _send_json_line(conn: socket.socket, payload: Dict[str, Any]) -> None:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    conn.sendall(raw)


def _recv_json_line(conn: socket.socket, timeout: float = 120.0) -> Optional[Dict[str, Any]]:
    conn.settimeout(timeout)
    buf = bytearray()
    while len(buf) < 1024 * 1024:
        try:
            chunk = conn.recv(4096)
        except OSError:
            return None
        if not chunk:
            break
        buf.extend(chunk)
        nl = buf.find(b"\n")
        if nl >= 0:
            try:
                return json.loads(buf[:nl].decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
    if buf:
        try:
            return json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
    return None


class CriuSessionServer:
    """Hosts one live `CriuGameSession` over a Unix domain JSON-RPC socket."""

    def __init__(
        self,
        session: CriuGameSession,
        store: SnapshotStore,
        sock_dir: Path = SESSION_SOCK_DIR,
    ) -> None:
        self.session = session
        self.store = store
        self.sock_dir = Path(sock_dir)
        self.session_id = f"wrap-{session.app_id}-{os.getpid()}"
        self.sock_path = self.sock_dir / f"{self.session_id}.sock"
        self.session.session_sock_path = self.sock_path

        self._op_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._srv: Optional[socket.socket] = None
        self._last_suspend: Optional[Dict[str, Any]] = None
        self._last_resume: Optional[Dict[str, Any]] = None

    def _status_payload(self) -> Dict[str, Any]:
        # Reconcile RUNNING state if the game exited on its own
        if self.session.state == "RUNNING" and self.session.pid > 0 and not is_pid_alive(self.session.pid):
            self.session.terminate()
        if self.session.state == "RUNNING" and not self._op_lock.locked():
            self.session.refresh_primary_layer_socket()
        return {
            "ok": True,
            "session_id": self.session_id,
            "sock_path": str(self.sock_path),
            "title": self.session.title,
            "app_id": self.session.app_id,
            "cwd": str(self.session.cwd),
            "pid": self.session.pid,
            "ns_pid": self.session.ns_pid,
            "state": self.session.state,
            "ipc_socket": str(self.session.ipc_socket),
            "suspended_slot_id": self.session.suspended_slot_id,
            "slot_raw_bytes": self.session.last_slot_raw_bytes,
            "slot_compressed_bytes": self.session.last_slot_compressed_bytes,
            "slot_vram_evicted_bytes": self.session.last_slot_vram_evicted_bytes,
            "compression_mb_per_sec": self.session.last_compression_mb_per_sec,
            "suspended_at_wall": self.session.suspended_at_wall,
            "game_on_microsd": self.session.game_on_microsd,
            "bg_compressing": self.session.bg_compressing,
            "bg_compress_progress": self.session.get_bg_compress_progress(),
            "last_error": self.session.last_error,
            "op_progress": self.session.get_progress_snapshot(),
            "persistent_log_path": str(self.session.persistent_log_path) if self.session.persistent_log_path else "",
            "game_log_path": str(self.session.game_log) if self.session.game_log else "",
            "live_log_path": str(self.session.live_log_path) if self.session.live_log_path else "",
            "live_logging": bool(self.session.live_logging),
            "thumbnail_data_url": self.session.last_thumbnail_data_url,
            "sentinel_pid": self.session.steam_proxy.sentinel_pid,
            "last_suspend": self._last_suspend,
            "last_resume": self._last_resume,
        }

    def _handle_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd", "")).upper()
        if cmd == "STATUS":
            return self._status_payload()

        if cmd == "SUSPEND":
            codec = str(req.get("codec") or self.store.config.compression or "zstd-fast")
            bg_opt = req.get("background_compress")
            with self._op_lock:
                drv = inspect_storage(self.session.cwd) if self.session.cwd.exists() else None
                out = self.session.suspend_to_disk(
                    store=self.store,
                    codec=codec,
                    game_on_microsd=bool(drv and drv.is_microsd),
                    background_compress=bool(bg_opt) if bg_opt is not None else None,
                )
                payload = {
                    "ok": out.ok,
                    "message": out.message,
                    "process_exited": out.process_exited,
                    "vram_evicted_bytes": out.vram_evicted_bytes,
                    "raw_bytes": out.raw_bytes,
                    "compressed_bytes": out.compressed_bytes,
                    "compression_ratio": out.compression_ratio,
                    "timings": asdict(out.timings),
                    "error_detail": out.error_detail,
                }
                if out.ok:
                    self._last_suspend = payload
                return payload

        if cmd == "RESUME":
            with self._op_lock:
                out = self.session.resume_from_disk(store=self.store, cleanup_slot=True)
                payload = {
                    "ok": out.ok,
                    "message": out.message,
                    "pid": out.pid,
                    "first_frame_ms": out.first_frame_ms,
                    "timings": asdict(out.timings),
                    "error_detail": out.error_detail,
                }
                if out.ok:
                    self._last_resume = payload
                return payload

        if cmd == "TERMINATE":
            if req.get("only_if_running") and self.session.state != "RUNNING":
                return {"ok": True, "message": f"Ignored terminate while state={self.session.state}"}
            discard_slot = bool(req.get("discard_slot", False))
            with self._op_lock:
                if req.get("only_if_running") and self.session.state != "RUNNING":
                    return {"ok": True, "message": f"Ignored terminate while state={self.session.state}"}
                self.session.terminate(store=self.store, discard_slot=discard_slot)
            self._stop_event.set()
            return {"ok": True, "message": f"Terminated {self.session.title}"}

        if cmd == "SET_LIVE_LOGGING":
            enabled = bool(req.get("enabled", False))
            self.session.set_live_logging(enabled)
            return {
                "ok": True,
                "live_logging": self.session.live_logging,
                "live_log_path": str(self.session.live_log_path) if self.session.live_log_path else "",
            }

        if cmd == "DISCARD":
            with self._op_lock:
                if self.session.state == "RUNNING":
                    return {"ok": False, "message": f"{self.session.title} is currently RUNNING; close or suspend it first."}
                self.session.terminate(store=self.store, discard_slot=True)
            self._stop_event.set()
            return {"ok": True, "message": f"Discarded suspended session & NVMe snapshot for {self.session.title}"}

        return {"ok": False, "message": f"Unknown command: {cmd}"}

    def serve_forever(self) -> None:
        self.sock_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.sock_dir, 0o700)
        if self.sock_path.exists():
            self.sock_path.unlink()

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        srv.listen(8)
        srv.settimeout(0.5)
        self._srv = srv
        active_workers: List[threading.Thread] = []

        try:
            while not self._stop_event.is_set():
                # Exit cleanly once the wrapped game has closed on its own (skip check mid-SUSPEND/RESUME!)
                if not self._op_lock.locked():
                    if self.session.state == "CLOSED":
                        self.session._log("Session server stopping: session.state == CLOSED")
                        # Wait for any in-flight terminate() on a worker thread to finish saving
                        # session-*-game.log and cleaning up session_dir before exiting the process.
                        self.session.terminate()
                        break
                    if self.session.state == "RUNNING" and self.session.pid > 0 and not is_pid_alive(self.session.pid):
                        self.session._log(f"Session server stopping: game host PID {self.session.pid} exited")
                        self.session.terminate()
                        break

                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break

                def _client_worker(c: socket.socket) -> None:
                    try:
                        req = _recv_json_line(c, timeout=10.0)
                        if req is not None:
                            try:
                                resp = self._handle_request(req)
                            except Exception as exc:
                                import traceback
                                resp = {
                                    "ok": False,
                                    "message": f"Session RPC error: {exc}",
                                    "error_detail": traceback.format_exc(),
                                }
                            try:
                                _send_json_line(c, resp)
                            except OSError:
                                pass
                    except OSError:
                        pass
                    finally:
                        try:
                            c.close()
                        except OSError:
                            pass

                th = threading.Thread(target=_client_worker, args=(conn,), daemon=True)
                active_workers.append(th)
                active_workers[:] = [t for t in active_workers if t.is_alive()]
                th.start()
        finally:
            # Give in-flight TERMINATE/DISCARD/SUSPEND reply writers a brief moment to flush
            # before the server process exits (prevents "Empty response from SleepyMachine session").
            for t in list(active_workers):
                t.join(timeout=2.0)
            try:
                srv.close()
            except OSError:
                pass
            try:
                self.sock_path.unlink(missing_ok=True)
            except OSError:
                pass


class RemoteCriuSessionClient:
    """Client for talking to a `sleepymachine-wrap` session socket."""

    def __init__(self, sock_path: Path, timeout: float = 120.0) -> None:
        self.sock_path = Path(sock_path)
        self.timeout = timeout

    def _call(self, payload: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
        cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cli.settimeout(timeout or self.timeout)
        cli.connect(str(self.sock_path))
        try:
            _send_json_line(cli, payload)
            resp = _recv_json_line(cli, timeout=timeout or self.timeout)
            if resp is None:
                return {"ok": False, "message": "Empty response from SleepyMachine session"}
            return resp
        finally:
            cli.close()

    def get_status(self) -> Dict[str, Any]:
        return self._call({"cmd": "STATUS"}, timeout=2.0)

    def suspend(self, codec: str = "zstd-1", background_compress: Optional[bool] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"cmd": "SUSPEND", "codec": codec}
        if background_compress is not None:
            payload["background_compress"] = bool(background_compress)
        return self._call(payload, timeout=120.0)

    def resume(self) -> Dict[str, Any]:
        return self._call({"cmd": "RESUME"}, timeout=120.0)

    def terminate(self, only_if_running: bool = False, discard_slot: bool = False) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"cmd": "TERMINATE"}
        if only_if_running:
            payload["only_if_running"] = True
        if discard_slot:
            payload["discard_slot"] = True
        return self._call(payload, timeout=10.0)

    def discard(self) -> Dict[str, Any]:
        return self._call({"cmd": "DISCARD"}, timeout=15.0)

    def set_live_logging(self, enabled: bool) -> Dict[str, Any]:
        return self._call({"cmd": "SET_LIVE_LOGGING", "enabled": bool(enabled)}, timeout=3.0)


def discover_remote_sessions(sock_dir: Path = SESSION_SOCK_DIR) -> List[Dict[str, Any]]:
    """Return live STATUS dicts for every active `sleepymachine-wrap` session."""
    results: List[Dict[str, Any]] = []
    if not sock_dir.is_dir():
        return results
    for sock_file in sorted(sock_dir.glob("*.sock")):
        try:
            st = RemoteCriuSessionClient(sock_file, timeout=1.0).get_status()
            if st.get("ok") and st.get("state") in ("RUNNING", "SUSPENDING", "RESUMING", "SUSPENDED"):
                results.append(st)
        except OSError:
            # Stale socket from a crashed/killed process — clean up
            try:
                sock_file.unlink(missing_ok=True)
            except OSError:
                pass
    return results
