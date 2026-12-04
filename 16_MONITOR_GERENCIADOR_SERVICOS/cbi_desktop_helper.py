# -*- coding: utf-8 -*-
"""
cbi_desktop_helper.py — Auxiliar Desktop de Sessão Interativa (Session 1+)
para monitoramento de input/janelas OEM, WM_CLOSE gracioso e reabertura de-elevada.

Roda na sessão do inspetor (sem elevação desnecessária) e comunica-se via
loopback autenticado por X-CBI-IPC-Token com o Serviço Session 0 (:8791).
100% Python 3.11 stdlib.
"""

from __future__ import annotations

import argparse
import ctypes
import getpass
import hmac
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

import cbi_network_models as models

_IS_WINDOWS = sys.platform.startswith("win")


def default_ipc_token_path() -> str:
    return os.path.join(models.get_agent_data_dir(), "ipc_token.key")


def load_or_create_ipc_token(token_path: Optional[str] = None) -> str:
    env_tok = os.environ.get("CBI_IPC_TOKEN", "").strip()
    if env_tok:
        return env_tok
    path = os.path.abspath(token_path) if token_path else default_ipc_token_path()
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        if val:
            return val
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tok = secrets.token_hex(32)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tok + "\n")
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    return tok


class WindowsDesktopOperations:
    """Operações na sessão interativa Session 1+ (Win32 ctypes)."""

    def get_input_idle_sec(self) -> Optional[float]:
        if not _IS_WINDOWS:
            return 999.0
        try:
            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            if not user32.GetLastInputInfo(ctypes.byref(lii)):
                return None
            tick = kernel32.GetTickCount()
            elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
            return round(elapsed_ms / 1000.0, 2)
        except Exception:
            return None

    def enumerate_windows(self) -> List[Dict[str, Any]]:
        if not _IS_WINDOWS:
            return []
        windows: List[Dict[str, Any]] = []
        owned_parents = set()
        try:
            user32 = ctypes.windll.user32
            GW_OWNER = 4
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            raw_items: List[Dict[str, Any]] = []

            def _cb(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                pid = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                length = user32.GetWindowTextLengthW(hwnd)
                title = ""
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    title = buf.value
                owner = user32.GetWindow(hwnd, GW_OWNER)
                if owner:
                    owned_parents.add(int(owner))
                raw_items.append(
                    {
                        "hwnd": int(hwnd),
                        "pid": int(pid.value),
                        "title": title,
                        "is_owned": bool(owner),
                        "enabled": bool(user32.IsWindowEnabled(hwnd)),
                    }
                )
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            for item in raw_items:
                has_modal = (item["hwnd"] in owned_parents) or (not item["enabled"])
                windows.append(
                    {
                        "hwnd": item["hwnd"],
                        "pid": item["pid"],
                        "title": item["title"],
                        "has_modal_child": has_modal,
                    }
                )
        except Exception:
            pass
        return windows

    def collect_telemetry(self) -> Dict[str, Any]:
        idle_sec = self.get_input_idle_sec()
        return {
            "timestamp": time.time(),
            "input_idle_sec": idle_sec,
            "username": getpass.getuser(),
            "windows": self.enumerate_windows(),
        }

    def send_wm_close(self, pids: List[int]) -> Dict[str, Any]:
        """Envia apenas WM_CLOSE gracioso; nunca executa TerminateProcess."""
        pid_set = {int(p) for p in pids}
        signaled: List[int] = []
        if _IS_WINDOWS and pid_set:
            try:
                user32 = ctypes.windll.user32
                WM_CLOSE = 0x0010
                for win in self.enumerate_windows():
                    if win["pid"] in pid_set and win.get("hwnd"):
                        user32.PostMessageW(win["hwnd"], WM_CLOSE, 0, 0)
                        if win["pid"] not in signaled:
                            signaled.append(win["pid"])
            except Exception as exc:
                return {"ok": False, "error": str(exc), "signaled_pids": signaled}
        return {"ok": True, "signaled_pids": signaled}

    def launch_oem(self, exe_path: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Inicia o OEM na sessão do usuário atual sem elevar privilégios."""
        if not exe_path or not os.path.exists(exe_path):
            return {"ok": False, "error": f"Executável não encontrado: {exe_path}"}
        work_dir = cwd or os.path.dirname(os.path.abspath(exe_path))
        try:
            proc = subprocess.Popen(
                [exe_path],
                cwd=work_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {"ok": True, "pid": proc.pid, "exe_path": exe_path}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class DesktopHelperServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = models.DESKTOP_HELPER_DEFAULT_PORT,
        ipc_token: Optional[str] = None,
        desktop_ops: Optional[Any] = None,
    ) -> None:
        self.ipc_token = ipc_token or load_or_create_ipc_token()
        self.desktop_ops = desktop_ops or WindowsDesktopOperations()
        super().__init__((host, port), _DesktopHelperHandler)


class _DesktopHelperHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _authorized(self) -> bool:
        tok = self.headers.get("X-CBI-IPC-Token", "").strip()
        expected = self.server.ipc_token
        return bool(tok and expected and hmac.compare_digest(tok, expected))

    def _send_json(self, status: int, data: Dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1024 * 1024))
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        if not self._authorized():
            self._send_json(401, models.make_error(models.ERR_UNAUTHORIZED, "Token IPC inválido."))
            return
        if self.path == "/desktop/v1/telemetry":
            self._send_json(200, self.server.desktop_ops.collect_telemetry())
            return
        self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, "Endpoint não encontrado."))

    def do_POST(self):
        if not self._authorized():
            self._send_json(401, models.make_error(models.ERR_UNAUTHORIZED, "Token IPC inválido."))
            return
        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(400, models.make_error(models.ERR_VALIDATION_ERROR, f"JSON inválido: {exc}"))
            return

        if self.path == "/desktop/v1/oem/close":
            pids = [int(p) for p in (body.get("pids") or [])]
            res = self.server.desktop_ops.send_wm_close(pids)
            self._send_json(200 if res.get("ok") else 500, res)
            return

        if self.path == "/desktop/v1/oem/reopen":
            exe_path = str(body.get("exe_path") or "")
            cwd = body.get("cwd")
            res = self.server.desktop_ops.launch_oem(exe_path, cwd=cwd)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, "Endpoint não encontrado."))


def _push_telemetry_loop(
    agent_url: str,
    ipc_token: str,
    helper_port: int,
    ops: WindowsDesktopOperations,
    stop_event: threading.Event,
) -> None:
    endpoint = f"{agent_url.rstrip('/')}/internal/v1/desktop-telemetry"
    while not stop_event.is_set():
        try:
            payload = ops.collect_telemetry()
            payload["helper_port"] = helper_port
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=raw,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-CBI-IPC-Token": ipc_token,
                },
            )
            with urllib.request.urlopen(req, timeout=1.5):
                pass
        except Exception:
            pass
        stop_event.wait(2.0)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="CBI Auxiliar Desktop (Session 1+)")
    parser.add_argument("--port", type=int, default=models.DESKTOP_HELPER_DEFAULT_PORT)
    parser.add_argument("--agent-url", default=f"http://127.0.0.1:{models.AGENT_DEFAULT_PORT}")
    args = parser.parse_args(argv)

    token = load_or_create_ipc_token()
    ops = WindowsDesktopOperations()
    srv = DesktopHelperServer(host="127.0.0.1", port=args.port, ipc_token=token, desktop_ops=ops)
    stop_evt = threading.Event()
    pusher = threading.Thread(
        target=_push_telemetry_loop,
        args=(args.agent_url, token, srv.server_address[1], ops, stop_evt),
        daemon=True,
    )
    pusher.start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_evt.set()
        srv.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
