# -*- coding: utf-8 -*-
"""
cbi_station_agent.py — Agente CBI de Estação (:8791).

Executa nas 5 máquinas de ensaio (como Serviço Windows / Tarefa SYSTEM no boot):
- Monitora bancos locais, árvore OEM (via AuxiliarDesktopCBI) e backends APxx.
- Executa gravações coordenadas e idempotentes (Idempotency-Key em SQLite).
- Fornece proxy local de leitura (com suporte a instância RO snapshot Paradox).
- Fornece gateway seguro de arquivos/pastas com upload em streaming e trava OEM.
- 100% Python 3.11 stdlib.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

import cbi_bridge_http_adapter as adapter
import cbi_desktop_helper as helper_mod
import cbi_idle_detector as idle_mod
import cbi_network_models as models
import cbi_oem_coordinator as coord_mod
import cbi_services_core as svc_core
import cbi_station_auth as auth

AGENT_VERSION = "1.0.0"
DEFAULT_MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MB


class IdempotencyStore:
    """Registro atômico de Idempotency-Key em SQLite (retenção padrão: 30 dias)."""

    def __init__(self, db_path: str, retention_days: int = 30) -> None:
        self.db_path = os.path.abspath(db_path)
        self.retention_days = int(retention_days)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    key TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    status_code INTEGER DEFAULT 200,
                    response_json TEXT DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def claim(self, key: str, request_hash: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        now = time.time()
        with self._lock, self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO idempotency_keys
                        (key, request_hash, state, status_code, response_json, created_at, updated_at)
                    VALUES (?, ?, 'IN_PROGRESS', 202, '{}', ?, ?)
                    """,
                    (key, request_hash, now, now),
                )
                conn.commit()
                return "CLAIMED", None
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT * FROM idempotency_keys WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    return "IN_PROGRESS", None
                if row["request_hash"] != request_hash:
                    return "PAYLOAD_MISMATCH", None
                st = row["state"]
                if st == "IN_PROGRESS":
                    return "IN_PROGRESS", None
                if st in ("SUCCEEDED", "CONFLICT"):
                    return "REPLAY", {
                        "status_code": int(row["status_code"]),
                        "body": json.loads(row["response_json"] or "{}"),
                    }
                # Erro transitório (FAILED) -> permite re-claim atômico
                conn.execute(
                    "UPDATE idempotency_keys SET state = 'IN_PROGRESS', updated_at = ? WHERE key = ?",
                    (now, key),
                )
                conn.commit()
                return "CLAIMED", None

    def complete(self, key: str, state: str, status_code: int, response_obj: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE idempotency_keys
                SET state = ?, status_code = ?, response_json = ?, updated_at = ?
                WHERE key = ?
                """,
                (state, int(status_code), json.dumps(response_obj, ensure_ascii=False), now, key),
            )
            conn.commit()

    def purge_expired(self, now: Optional[float] = None) -> int:
        cur = time.time() if now is None else float(now)
        cutoff = cur - (self.retention_days * 86400.0)
        with self._lock, self._connect() as conn:
            cur_res = conn.execute("DELETE FROM idempotency_keys WHERE created_at < ?", (cutoff,))
            conn.commit()
            return int(cur_res.rowcount or 0)


class SafeFileGateway:
    """Gateway allowlisted para listagem, download e upload em streaming sem SMB."""

    def __init__(
        self,
        roots: List[models.FileRootRule],
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> None:
        self.roots: Dict[str, models.FileRootRule] = {r.id: r for r in roots}
        self.max_upload_bytes = int(max_upload_bytes)

    def resolve_safe_path(self, root_id: str, rel_path: str = "") -> Tuple[models.FileRootRule, str]:
        rule = self.roots.get(str(root_id or ""))
        if rule is None:
            raise PermissionError(f"Raiz não autorizada: {root_id}")

        base_real = os.path.realpath(os.path.abspath(rule.path))
        rel_clean = str(rel_path or "").strip().replace("\\", "/")
        if rel_clean.startswith("/") or (len(rel_clean) >= 2 and rel_clean[1] == ":"):
            raise PermissionError("Caminho absoluto não permitido.")
        parts = [p for p in rel_clean.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise PermissionError("Traversal '..' bloqueado.")

        target_real = os.path.realpath(os.path.join(base_real, *parts))
        if target_real != base_real and not target_real.startswith(base_real + os.sep):
            raise PermissionError("Caminho escapa da raiz autorizada.")
        return rule, target_real

    def list_entries(self, root_id: str, rel_path: str = "", page: int = 1, page_size: int = 100) -> Dict[str, Any]:
        rule, target = self.resolve_safe_path(root_id, rel_path)
        if not os.path.exists(target):
            return {
                "ok": True,
                "root": {"id": rule.id, "label": rule.label, "kind": rule.kind, "allow_upload": rule.allow_upload},
                "path": rel_path,
                "items": [],
                "pagination": {"page": page, "pageSize": page_size, "totalItems": 0, "totalPages": 1},
            }
        if not os.path.isdir(target):
            raise ValueError("Caminho informado não é um diretório.")

        entries = []
        for fn in sorted(os.listdir(target)):
            full = os.path.join(target, fn)
            try:
                st = os.stat(full)
                is_dir = os.path.isdir(full)
                entries.append(
                    {
                        "name": fn,
                        "is_dir": is_dir,
                        "size": 0 if is_dir else int(st.st_size),
                        "mtime": float(st.st_mtime),
                    }
                )
            except OSError:
                continue
        entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
        total = len(entries)
        ps = max(1, min(500, int(page_size)))
        pg = max(1, int(page))
        total_pages = max(1, (total + ps - 1) // ps)
        start = (pg - 1) * ps
        return {
            "ok": True,
            "root": {"id": rule.id, "label": rule.label, "kind": rule.kind, "allow_upload": rule.allow_upload},
            "path": rel_path,
            "items": entries[start : start + ps],
            "pagination": {"page": pg, "pageSize": ps, "totalItems": total, "totalPages": total_pages},
        }


class HttpDesktopBridge:
    """Ponte do Serviço Session 0 para o AuxiliarDesktopCBI na Session 1+."""

    def __init__(self, ipc_token: str, default_port: int = models.DESKTOP_HELPER_DEFAULT_PORT) -> None:
        self.ipc_token = ipc_token
        self.helper_port = int(default_port)

    def _call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        raw = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.helper_port, timeout=4.0)
        try:
            conn.request(
                method,
                path,
                body=raw if method != "GET" else None,
                headers={
                    "Content-Type": "application/json",
                    "X-CBI-IPC-Token": self.ipc_token,
                },
            )
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            return json.loads(data) if data else {"ok": resp.status < 400}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            conn.close()

    def close_oem(self, pids: List[int]) -> Dict[str, Any]:
        return self._call("POST", "/desktop/v1/oem/close", {"pids": pids})

    def reopen_oem(self, exe_path: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        return self._call("POST", "/desktop/v1/oem/reopen", {"exe_path": exe_path, "cwd": cwd})


class StationAgentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = models.AGENT_DEFAULT_PORT,
        station_config: Optional[models.StationConfig] = None,
        secret: Optional[str] = None,
        ipc_token: Optional[str] = None,
        data_dir: Optional[str] = None,
        idle_detector: Optional[idle_mod.OemIdleDetector] = None,
        desktop_bridge: Optional[Any] = None,
        validate_db_fn: Optional[Callable[[str], bool]] = None,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> None:
        self.started_at = time.time()
        self.station_config = station_config or models.DEFAULT_STATIONS["PC01"]
        self.secret = secret or auth.load_or_create_secret(for_agent=True)
        self.ipc_token = ipc_token or helper_mod.load_or_create_ipc_token()
        self.data_dir = os.path.abspath(data_dir) if data_dir else models.get_agent_data_dir()
        os.makedirs(self.data_dir, exist_ok=True)

        self._telemetry_lock = threading.Lock()
        self._desktop_telemetry: Optional[Dict[str, Any]] = None

        self.app_bindings: Dict[str, models.AppStationBinding] = {
            a.app_id: a for a in self.station_config.apps
        }
        self.idempotency_store = IdempotencyStore(
            os.path.join(self.data_dir, f"agent_idempotency_{self.station_config.station_id}.sqlite")
        )
        self.file_gateway = SafeFileGateway(
            self.station_config.file_roots,
            max_upload_bytes=max_upload_bytes,
        )
        self.desktop_bridge = desktop_bridge or HttpDesktopBridge(self.ipc_token)
        self.idle_detector = idle_detector or idle_mod.OemIdleDetector(
            probe=idle_mod.SystemProcessProbe(),
            helper_state_provider=self.get_desktop_telemetry,
        )
        self.validate_db_fn = validate_db_fn
        self.snapshot_dirs: Dict[str, Dict[str, str]] = {}
        self.ro_ports: Dict[str, int] = {}

        self.coordinator = coord_mod.OemWriteCoordinator(
            app_bindings=self.app_bindings,
            idle_detector=self.idle_detector,
            desktop_bridge=self.desktop_bridge,
            backup_root=os.path.join(self.data_dir, "backups"),
            snapshot_root=os.path.join(self.data_dir, "snapshots"),
            reload_snapshot_fn=self._on_snapshot_refreshed,
        )
        super().__init__((host, port), _StationAgentHandler)

    def update_desktop_telemetry(self, payload: Dict[str, Any]) -> None:
        with self._telemetry_lock:
            self._desktop_telemetry = dict(payload)
            if isinstance(self.desktop_bridge, HttpDesktopBridge) and payload.get("helper_port"):
                self.desktop_bridge.helper_port = int(payload["helper_port"])

    def get_desktop_telemetry(self) -> Optional[Dict[str, Any]]:
        with self._telemetry_lock:
            return dict(self._desktop_telemetry) if self._desktop_telemetry else None

    def _on_snapshot_refreshed(self, app_id: str, dirs: Dict[str, str]) -> None:
        self.snapshot_dirs[app_id] = dict(dirs)
        ro_port = self.ro_ports.get(app_id)
        if ro_port:
            try:
                body = json.dumps(
                    {"db_path": dirs.get("db_dir", ""), "aux_dir": dirs.get("aux_dir", "")}
                ).encode("utf-8")
                conn = http.client.HTTPConnection("127.0.0.1", ro_port, timeout=2.0)
                conn.request("POST", "/api/cbi-db/reload-snapshot", body=body, headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                conn.close()
            except Exception:
                pass

    def _probe_local_http(self, port: int, path: str = "/") -> Tuple[bool, Optional[int]]:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=0.8)
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            return True, resp.status
        except Exception:
            return False, None

    def _forward_to_local_app(
        self,
        app_id: str,
        method: str,
        subpath: str,
        body_bytes: bytes = b"",
        headers: Optional[Dict[str, str]] = None,
        use_ro_if_available: bool = False,
    ) -> Tuple[int, Dict[str, str], bytes]:
        app = self.app_bindings.get(app_id)
        if app is None:
            raw = json.dumps(models.make_error(models.ERR_VALIDATION_ERROR, f"App {app_id} não pertence a esta estação.")).encode()
            return 404, {"Content-Type": "application/json"}, raw

        target_port = int(app.port)
        if use_ro_if_available and app_id in self.ro_ports:
            ro_p = self.ro_ports[app_id]
            ok_ro, _ = self._probe_local_http(ro_p, "/api/cbi-db/status")
            if ok_ro:
                target_port = ro_p

        fwd_headers = {"Content-Type": "application/json"}
        if headers:
            for k, v in headers.items():
                if k.lower() in ("content-type", "accept"):
                    fwd_headers[k] = v

        conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=15.0)
        try:
            conn.request(method, subpath, body=body_bytes if method in ("POST", "PUT", "PATCH") else None, headers=fwd_headers)
            resp = conn.getresponse()
            resp_bytes = resp.read()
            resp_hdrs = {k: v for k, v in resp.getheaders() if k.lower() not in ("transfer-encoding", "connection", "content-length")}
            return resp.status, resp_hdrs, resp_bytes
        except Exception as exc:
            err = models.make_error(models.ERR_DB_UNAVAILABLE, f"Falha ao conectar no backend local {app_id} (:{target_port}): {exc}")
            return 503, {"Content-Type": "application/json"}, json.dumps(err).encode("utf-8")
        finally:
            conn.close()

    def _default_validate_db(self, app_id: str) -> bool:
        if self.validate_db_fn is not None:
            return bool(self.validate_db_fn(app_id))
        app = self.app_bindings.get(app_id)
        if app is None:
            return False
        if app.db_kind == "duf_dir":
            return os.path.isdir(app.db_path)
        if app.db_kind == "netbrake_dir":
            return os.path.isdir(app.db_path) and os.path.isfile(os.path.join(app.db_path, "CadVeiculo.DB"))
        if os.path.isfile(app.db_path):
            return os.path.getsize(app.db_path) > 0
        # Fallback: checar endpoint de status do backend local se arquivo padrão não existir em ambiente mock
        ok_http, st = self._probe_local_http(app.port, "/api/cbi-db/status")
        return bool(ok_http and st == 200)

    def _fetch_one_json(self, app_id: str, path: str) -> Optional[Dict[str, Any]]:
        st, _, raw = self._forward_to_local_app(app_id, "GET", path)
        if st >= 400:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _fetch_list_json(self, app_id: str) -> List[Dict[str, Any]]:
        list_path = "/api/records?limit=5000" if app_id == "AP02" else "/api/laudos?limit=5000"
        st, _, raw = self._forward_to_local_app(app_id, "GET", list_path)
        if st >= 400:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                for key in ("records", "items", "laudos", "data"):
                    if isinstance(data.get(key), list):
                        return data[key]
        except Exception:
            pass
        return []

    def get_health_payload(self) -> Dict[str, Any]:
        tel = self.get_desktop_telemetry()
        interactive = bool(self.idle_detector.probe.has_active_interactive_session())
        helper_alive = bool(tel and (time.time() - float(tel.get("timestamp") or 0.0)) <= 10.0)
        try:
            usage = shutil.disk_usage(self.data_dir)
            free_gb = round(usage.free / (1024 ** 3), 2)
        except OSError:
            free_gb = 0.0

        vs_conflicts = {}
        for aid, app in self.app_bindings.items():
            if app.db_kind == "netbrake_dir":
                vs_conflicts[aid] = idle_mod.check_virtualstore_conflict(app.db_path)

        return {
            "ok": True,
            "station_id": self.station_config.station_id,
            "hostname": socket.gethostname(),
            "agent_version": AGENT_VERSION,
            "uptime_sec": int(time.time() - self.started_at),
            "utc_time": time.time(),
            "session_mode": "ACTIVE_USER" if interactive else "LOGIN_SCREEN",
            "desktop_helper_online": helper_alive,
            "disk_free_gb": free_gb,
            "virtualstore": vs_conflicts,
        }

    def get_status_payload(self) -> Dict[str, Any]:
        apps_status: Dict[str, Any] = {}
        for aid, app in self.app_bindings.items():
            watch = self.coordinator._watch_paths(app)
            oem_eval = self.idle_detector.evaluate(aid, app.oem, watch)
            backend_online, http_code = self._probe_local_http(app.port, "/api/cbi-db/status")
            if not backend_online:
                backend_online, http_code = self._probe_local_http(app.port, "/")
            db_ok = self._default_validate_db(aid)
            fb_mode = None
            if app.db_kind == "firebird_file":
                fb_mode = coord_mod.detect_firebird_mode(app.db_path, probe_fn=self.coordinator.firebird_probe_fn)

            vs = (
                idle_mod.check_virtualstore_conflict(app.db_path)
                if app.db_kind == "netbrake_dir"
                else {"conflict": False}
            )
            apps_status[aid] = {
                "app_id": aid,
                "service_id": app.service_id,
                "name": app.name,
                "port": app.port,
                "db_kind": app.db_kind,
                "db_path": app.db_path,
                "db_available": db_ok,
                "firebird_mode": fb_mode,
                "backend_online": backend_online,
                "backend_http": http_code,
                "write_in_progress": self.coordinator.is_write_in_progress(aid),
                "virtualstore_conflict": bool(vs.get("conflict")),
                "oem": oem_eval,
            }
        return {
            "ok": True,
            "station_id": self.station_config.station_id,
            "health": self.get_health_payload(),
            "apps": apps_status,
        }

    def control_local_service(self, app_id: str, action: str) -> Tuple[int, Dict[str, Any]]:
        app = self.app_bindings.get(app_id)
        if app is None:
            return 404, models.make_error(models.ERR_VALIDATION_ERROR, f"App {app_id} desconhecido.")
        act = str(action or "").lower()
        if act == "start":
            res = svc_core.start_service(app.service_id, prefer_exe=True, extra_args=["--headless"])
        elif act == "stop":
            res = svc_core.terminate_service(app.service_id, force=False)
        elif act == "restart":
            res = svc_core.restart_service(app.service_id, force=False, prefer_exe=True)
        else:
            return 400, models.make_error(models.ERR_VALIDATION_ERROR, f"Ação inválida: {action}")
        return (200 if res.get("ok") else 500), res

    def control_oem(self, app_id: str, action: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        app = self.app_bindings.get(app_id)
        if app is None:
            return 404, models.make_error(models.ERR_VALIDATION_ERROR, f"App {app_id} desconhecido.")
        act = str(action or "").lower()
        watch = self.coordinator._watch_paths(app)
        if act == "check_idle":
            return 200, {"ok": True, "oem": self.idle_detector.evaluate(app_id, app.oem, watch)}
        if act == "close_safe":
            ev = self.idle_detector.evaluate(app_id, app.oem, watch)
            if not ev.get("safe_to_close"):
                code = models.oem_state_to_error_code(ev.get("state", models.OEM_UNKNOWN_BLOCKED))
                return 409, models.make_error(code, "; ".join(ev.get("reasons") or []), {"oem": ev})
            if not ev.get("oem_running"):
                return 200, {"ok": True, "message": "Software OEM já está fechado.", "oem": ev}
            res = self.desktop_bridge.close_oem(ev.get("pids") or [])
            return (200 if res.get("ok") else 500), res
        if act == "reopen":
            tree = self.idle_detector.probe.find_oem_process_tree(app.oem.exe_names)
            if tree:
                return 200, {"ok": True, "message": "Software OEM já está em execução.", "pids": [p["pid"] for p in tree]}
            exe = self.coordinator._resolve_reopen_exe(app, [])
            if not exe:
                return 404, models.make_error(models.ERR_VALIDATION_ERROR, "Executável OEM não encontrado na estação.")
            res = self.desktop_bridge.reopen_oem(exe, cwd=os.path.dirname(exe))
            return (200 if res.get("ok") else 500), res
        if act == "force_close":
            if not body.get("confirm") or not str(body.get("reason") or "").strip():
                return 400, models.make_error(
                    models.ERR_VALIDATION_ERROR,
                    "force_close exige confirm=true e reason obrigatório para auditoria.",
                )
            tree = self.idle_detector.probe.find_oem_process_tree(app.oem.exe_names)
            pids = [int(p["pid"]) for p in tree]
            killed = []
            for pid in pids:
                ok_kill, _ = svc_core._kill_pid_tree(pid, force=True)
                if ok_kill:
                    killed.append(pid)
            return 200, {"ok": True, "forced": True, "killed_pids": killed, "reason": body.get("reason")}
        return 400, models.make_error(models.ERR_VALIDATION_ERROR, f"Ação OEM desconhecida: {action}")

    def execute_coordinated_job(self, app_id: str, idempotency_key: str, raw_body: bytes, req: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not idempotency_key:
            return 400, models.make_error(models.ERR_VALIDATION_ERROR, "Cabeçalho Idempotency-Key obrigatório.")
        req_hash = auth.compute_sha256_bytes(raw_body)
        claim_state, cached = self.idempotency_store.claim(idempotency_key, req_hash)
        if claim_state == "PAYLOAD_MISMATCH":
            return 422, models.make_error(models.ERR_IDEMPOTENCY_PAYLOAD_MISMATCH, "Idempotency-Key reutilizada com payload diferente.")
        if claim_state == "IN_PROGRESS":
            return 409, models.make_error(models.ERR_LOCK_BUSY, "Operação com a mesma Idempotency-Key já está em execução.")
        if claim_state == "REPLAY" and cached is not None:
            return cached["status_code"], cached["body"]

        job_type = str(req.get("job_type") or "HTTP_FORWARD").upper()
        try:
            if job_type == "CALIBRATION_SYNC":
                app = self.app_bindings.get(app_id)
                if app is None:
                    res = models.make_error(models.ERR_VALIDATION_ERROR, f"App {app_id} desconhecido.")
                    self.idempotency_store.complete(idempotency_key, "FAILED", 404, res)
                    return 404, res
                spec_svc = next((s for s in svc_core.SERVICE_CATALOG if s.id == app.service_id), None)
                app_dir = spec_svc.resolve_cwd(svc_core.discover_ecosystem_root()) if spec_svc else os.path.dirname(app.db_path)
                res = adapter.translate_calibration_sync(app_id, req.get("payload") or {}, app_dir)
                self.idempotency_store.complete(idempotency_key, "SUCCEEDED", 200, res)
                return 200, res

            # HTTP_FORWARD ou BRIDGE_SYNC_LAUDO dentro de OemWriteCoordinator
            def _write_action() -> Dict[str, Any]:
                if job_type == "BRIDGE_SYNC_LAUDO":
                    calls = adapter.translate_bridge_laudo_to_http(app_id, req.get("payload") or {})
                    call_results = []
                    for c in calls:
                        c_body = json.dumps(c["body"], ensure_ascii=False).encode("utf-8")
                        st, _, r_bytes = self._forward_to_local_app(app_id, c["method"], c["subpath"], c_body)
                        if st >= 400:
                            raise RuntimeError(f"Backend {app_id} retornou HTTP {st}: {r_bytes.decode('utf-8', errors='replace')}")
                        call_results.append(json.loads(r_bytes.decode("utf-8") or "{}"))
                    return {"ok": True, "job_type": job_type, "results": call_results}

                method = str(req.get("method") or "POST").upper()
                subpath = str(req.get("subpath") or "/")
                base_hash = req.get("base_record_hash")
                bkey = req.get("business_key")
                tid_hint = req.get("target_id_hint")
                c_res = adapter.resolve_conflict_and_target(
                    app_id=app_id,
                    method=method,
                    subpath=subpath,
                    base_record_hash=base_hash,
                    business_key=bkey,
                    fetch_one_fn=lambda p: self._fetch_one_json(app_id, p),
                    fetch_list_fn=lambda: self._fetch_list_json(app_id),
                    target_id_hint=tid_hint,
                )
                if not c_res.get("ok"):
                    return {
                        "ok": False,
                        "conflict": True,
                        "error": models.make_error(
                            models.ERR_CONFLICT,
                            "Registro alterado na estação antes da sincronização.",
                            c_res,
                        )["error"],
                    }

                resolved_subpath = c_res["resolved_subpath"]
                payload = req.get("payload")
                fwd_body = b"" if payload is None else (
                    payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                )
                st, _, r_bytes = self._forward_to_local_app(app_id, method, resolved_subpath, fwd_body)
                if st >= 400:
                    raise RuntimeError(f"Backend {app_id} HTTP {st}: {r_bytes.decode('utf-8', errors='replace')}")
                parsed = {}
                try:
                    parsed = json.loads(r_bytes.decode("utf-8") or "{}")
                except Exception:
                    parsed = {"raw": r_bytes.decode("utf-8", errors="replace")}
                return {"ok": True, "backend_status": st, "backend_response": parsed, "remapped": c_res.get("remapped", False)}

            res = self.coordinator.run_coordinated_write(
                app_id,
                _write_action,
                validate_fn=lambda: self._default_validate_db(app_id),
            )
            if res.get("conflict"):
                self.idempotency_store.complete(idempotency_key, "CONFLICT", 409, res)
                return 409, res
            if res.get("ok"):
                self.idempotency_store.complete(idempotency_key, "SUCCEEDED", 200, res)
                return 200, res

            err_code = (res.get("error") or {}).get("code")
            http_status = 409 if err_code in (models.ERR_OEM_BUSY_TESTING, models.ERR_OEM_BUSY_CONFIGURING, models.ERR_OEM_IDLE_UNKNOWN, models.ERR_OEM_CLOSE_TIMEOUT, models.ERR_VIRTUALSTORE_CONFLICT_BLOCKED) else 500
            self.idempotency_store.complete(idempotency_key, "FAILED", http_status, res)
            return http_status, res
        except Exception as exc:
            err = models.make_error(models.ERR_INTERNAL_ERROR, str(exc))
            self.idempotency_store.complete(idempotency_key, "FAILED", 500, err)
            return 500, err


class _StationAgentHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, status: int, data: Dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body_bytes(self) -> bytes:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _verify_hmac(self, body_sha256: str) -> bool:
        ok, _, code = auth.verify_request(
            self.server.secret,
            self.command,
            self.path,
            self.headers,
            body_sha256,
        )
        if not ok:
            status = 401 if code == models.ERR_UNAUTHORIZED else 403
            self._send_json(status, models.make_error(code, "Falha de autenticação HMAC na LAN."))
            return False
        return True

    def _verify_ipc_token(self) -> bool:
        tok = self.headers.get("X-CBI-IPC-Token", "").strip()
        if tok and hmac.compare_digest(tok, self.server.ipc_token):
            return True
        self._send_json(401, models.make_error(models.ERR_UNAUTHORIZED, "Token IPC inválido."))
        return False

    def do_GET(self):
        if not self._verify_hmac(auth.compute_sha256_bytes(b"")):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/agent/v1/health":
            self._send_json(200, self.server.get_health_payload())
            return

        if path == "/agent/v1/status":
            self._send_json(200, self.server.get_status_payload())
            return

        if path.startswith("/agent/v1/apps/") and "/proxy/" in path:
            rest = path[len("/agent/v1/apps/") :]
            app_id, _, sub = rest.partition("/proxy")
            sub_with_q = (sub or "/") + (f"?{parsed.query}" if parsed.query else "")
            st, hdrs, rbytes = self.server._forward_to_local_app(
                app_id.upper(), "GET", sub_with_q, use_ro_if_available=True
            )
            self.send_response(st)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(rbytes)))
            self.end_headers()
            self.wfile.write(rbytes)
            return

        if path == "/agent/v1/files":
            root_id = (qs.get("root") or [""])[0]
            rel_path = (qs.get("path") or [""])[0]
            page = int((qs.get("page") or ["1"])[0])
            page_size = int((qs.get("pageSize") or ["100"])[0])
            try:
                res = self.server.file_gateway.list_entries(root_id, rel_path, page, page_size)
                self._send_json(200, res)
            except PermissionError as exc:
                self._send_json(403, models.make_error(models.ERR_PATH_FORBIDDEN, str(exc)))
            except Exception as exc:
                self._send_json(400, models.make_error(models.ERR_VALIDATION_ERROR, str(exc)))
            return

        if path == "/agent/v1/files/download":
            root_id = (qs.get("root") or [""])[0]
            rel_path = (qs.get("path") or [""])[0]
            try:
                _, target = self.server.file_gateway.resolve_safe_path(root_id, rel_path)
                if not os.path.isfile(target):
                    self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, "Arquivo não encontrado."))
                    return
                size = os.path.getsize(target)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(target)}"')
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(target, "rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except PermissionError as exc:
                self._send_json(403, models.make_error(models.ERR_PATH_FORBIDDEN, str(exc)))
            except Exception as exc:
                self._send_json(500, models.make_error(models.ERR_INTERNAL_ERROR, str(exc)))
            return

        self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, "Endpoint não encontrado."))

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/internal/v1/desktop-telemetry":
            if not self._verify_ipc_token():
                return
            raw = self._read_body_bytes()
            payload = json.loads(raw.decode("utf-8") or "{}")
            self.server.update_desktop_telemetry(payload)
            self._send_json(200, {"ok": True})
            return

        raw = self._read_body_bytes()
        if not self._verify_hmac(auth.compute_sha256_bytes(raw)):
            return

        try:
            body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
        except Exception as exc:
            self._send_json(400, models.make_error(models.ERR_VALIDATION_ERROR, f"JSON inválido: {exc}"))
            return

        # /agent/v1/apps/{app_id}/service/{action}
        parts = [p for p in path.split("/") if p]
        if len(parts) == 6 and parts[:3] == ["agent", "v1", "apps"] and parts[4] == "service":
            st, res = self.server.control_local_service(parts[3].upper(), parts[5])
            self._send_json(st, res)
            return

        # /agent/v1/apps/{app_id}/oem/{action}
        if len(parts) == 6 and parts[:3] == ["agent", "v1", "apps"] and parts[4] == "oem":
            st, res = self.server.control_oem(parts[3].upper(), parts[5], body)
            self._send_json(st, res)
            return

        # /agent/v1/apps/{app_id}/execute
        if len(parts) == 5 and parts[:3] == ["agent", "v1", "apps"] and parts[4] == "execute":
            idem = self.headers.get("Idempotency-Key", "").strip()
            st, res = self.server.execute_coordinated_job(parts[3].upper(), idem, raw, body)
            self._send_json(st, res)
            return

        # /agent/v1/files/backup/{app_id}
        if len(parts) == 5 and parts[:4] == ["agent", "v1", "files", "backup"]:
            app_id = parts[4].upper()
            app = self.server.app_bindings.get(app_id)
            if app is None:
                self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, f"App {app_id} desconhecido."))
                return
            targets = coord_mod._collect_app_backup_targets(app)
            zip_path = coord_mod.create_prewrite_backup(
                app_id, targets, os.path.join(self.server.data_dir, "backups"), self.server.coordinator.max_backups_keep
            )
            self._send_json(200, {"ok": True, "app_id": app_id, "backup_zip": zip_path})
            return

        # /agent/v1/files/restore/{app_id}
        if len(parts) == 5 and parts[:4] == ["agent", "v1", "files", "restore"]:
            app_id = parts[4].upper()
            zip_path = str(body.get("backup_zip") or "")
            res = self.server.coordinator.run_coordinated_write(
                app_id,
                lambda: coord_mod.restore_backup_zip(zip_path),
                validate_fn=lambda: self.server._default_validate_db(app_id),
                is_file_replace=True,
            )
            self._send_json(200 if res.get("ok") else 409, res)
            return

        self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, "Endpoint não encontrado."))

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/agent/v1/files/upload":
            if not self._verify_hmac(auth.compute_sha256_bytes(b"")):
                return
            self._send_json(404, models.make_error(models.ERR_VALIDATION_ERROR, "Endpoint não encontrado."))
            return

        # 1. Pré-valida HMAC contra X-CBI-Body-SHA256 declarado ANTES de gravar qualquer byte em disco
        declared_sha = self.headers.get("X-CBI-Body-SHA256", "").strip().lower()
        if not self._verify_hmac(declared_sha):
            return

        # 2. Pré-valida caminho e regras da raiz allowlisted
        qs = urllib.parse.parse_qs(parsed.query)
        root_id = (qs.get("root") or [""])[0]
        rel_path = (qs.get("path") or [""])[0]
        overwrite = (qs.get("overwrite") or ["true"])[0].lower() in ("1", "true", "yes")
        idem = self.headers.get("Idempotency-Key", "").strip()

        try:
            rule, target = self.server.file_gateway.resolve_safe_path(root_id, rel_path)
        except PermissionError as exc:
            self._send_json(403, models.make_error(models.ERR_PATH_FORBIDDEN, str(exc)))
            return
        if not rule.allow_upload:
            self._send_json(403, models.make_error(models.ERR_PATH_FORBIDDEN, "Upload desabilitado nesta raiz."))
            return
        if os.path.exists(target) and not overwrite:
            self._send_json(409, models.make_error(models.ERR_CONFLICT, "Arquivo destino já existe (overwrite=false)."))
            return

        content_length = int(self.headers.get("Content-Length") or "0")
        if content_length > self.server.file_gateway.max_upload_bytes:
            self._send_json(413, models.make_error(models.ERR_PAYLOAD_TOO_LARGE, "Arquivo excede limite máximo de upload."))
            return

        os.makedirs(os.path.dirname(target), exist_ok=True)
        stage_tmp = os.path.join(self.server.data_dir, f"upload_{os.getpid()}_{threading.get_ident()}.tmp")
        h = hashlib.sha256()
        remaining = content_length
        total_written = 0
        try:
            with open(stage_tmp, "wb") as out_f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > self.server.file_gateway.max_upload_bytes:
                        raise OverflowError("Upload excedeu limite.")
                    h.update(chunk)
                    out_f.write(chunk)
                    remaining -= len(chunk)
        except OverflowError as exc:
            try:
                os.unlink(stage_tmp)
            except OSError:
                pass
            self._send_json(413, models.make_error(models.ERR_PAYLOAD_TOO_LARGE, str(exc)))
            return

        stream_sha = h.hexdigest()
        if not hmac.compare_digest(stream_sha, declared_sha):
            try:
                os.unlink(stage_tmp)
            except OSError:
                pass
            self._send_json(403, models.make_error(models.ERR_INVALID_SIGNATURE, "SHA-256 do corpo diverge do cabeçalho assinado."))
            return

        if idem:
            claim_state, cached = self.server.idempotency_store.claim(idem, stream_sha)
            if claim_state == "PAYLOAD_MISMATCH":
                os.unlink(stage_tmp)
                self._send_json(422, models.make_error(models.ERR_IDEMPOTENCY_PAYLOAD_MISMATCH, "Idempotency-Key com hash divergente."))
                return
            if claim_state == "IN_PROGRESS":
                os.unlink(stage_tmp)
                self._send_json(409, models.make_error(models.ERR_LOCK_BUSY, "Upload em andamento."))
                return
            if claim_state == "REPLAY" and cached is not None:
                os.unlink(stage_tmp)
                self._send_json(cached["status_code"], cached["body"])
                return

        try:
            if rule.kind == "aux_dir" or not rule.app_id:
                os.replace(stage_tmp, target)
                res = {"ok": True, "path": target, "sha256": stream_sha, "size": total_written}
                if idem:
                    self.server.idempotency_store.complete(idem, "SUCCEEDED", 200, res)
                self._send_json(200, res)
                return

            # Destino em pasta de banco de dados (db_dir) -> coordenador OEM + backup + validação + rollback obrigatório!
            def _replace_db_file() -> Dict[str, Any]:
                os.replace(stage_tmp, target)
                return {"ok": True, "path": target, "sha256": stream_sha, "size": total_written}

            res = self.server.coordinator.run_coordinated_write(
                rule.app_id,
                _replace_db_file,
                validate_fn=lambda: self.server._default_validate_db(rule.app_id),
                is_file_replace=True,
                target_backup_files=[target] if os.path.isfile(target) else None,
            )
            if os.path.exists(stage_tmp):
                try:
                    os.unlink(stage_tmp)
                except OSError:
                    pass
            st_code = 200 if res.get("ok") else 409
            if idem:
                self.server.idempotency_store.complete(idem, "SUCCEEDED" if res.get("ok") else "FAILED", st_code, res)
            self._send_json(st_code, res)
        except Exception as exc:
            if os.path.exists(stage_tmp):
                try:
                    os.unlink(stage_tmp)
                except OSError:
                    pass
            err = models.make_error(models.ERR_INTERNAL_ERROR, str(exc))
            if idem:
                self.server.idempotency_store.complete(idem, "FAILED", 500, err)
            self._send_json(500, err)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="CBI Agente de Estação (Session 0)")
    parser.add_argument("--station-id", default=os.environ.get("CBI_STATION_ID", "PC01"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=models.AGENT_DEFAULT_PORT)
    parser.add_argument("--config", default=None)
    parser.add_argument("--run-console", action="store_true")
    parser.add_argument("--run-service", action="store_true")
    args = parser.parse_args(argv)

    cfg_path = args.config or os.path.join(models.get_agent_data_dir(), "station_config.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as fh:
            raw_st = json.load(fh)
        st_cfg = models.station_from_dict(raw_st)
    else:
        st_id = str(args.station_id).upper()
        st_cfg = models.DEFAULT_STATIONS.get(st_id, models.DEFAULT_STATIONS["PC01"])

    srv = StationAgentServer(host=args.host, port=args.port or st_cfg.agent_port, station_config=st_cfg)
    print(f"[CBI-AGENTE] Estação {st_cfg.station_id} escutando em {args.host}:{srv.server_address[1]}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
