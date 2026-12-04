# -*- coding: utf-8 -*-
"""
cbi_oem_coordinator.py — Coordenador Transacional de Múltipla Execução e Bancos OEM.

Responsabilidades:
- Lock serializado independente por app_id (AP01 e AP02 não bloqueiam um ao outro).
- Autodetecção Firebird (CONCURRENT_3050 vs EXCLUSIVE_CYCLE).
- Snapshot somente leitura para bancos Paradox (AP02, AP03, AP07) sem fechar OEM.
- Janela segura de gravação (BACKUP -> WM_CLOSE -> confirmar saída & remoção de .LCK ->
  GRAVAR -> VALIDAR -> ROLLBACK se falhar -> ATUALIZAR SNAPSHOT -> REABRIR OEM).
- 100% Python 3.11 stdlib.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import time
import zipfile
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import cbi_idle_detector as idle_mod
import cbi_network_models as models

FB_MODE_CONCURRENT_3050 = "CONCURRENT_3050"
FB_MODE_EXCLUSIVE_CYCLE = "EXCLUSIVE_CYCLE"

_PARADOX_SNAPSHOT_EXTS = (".db", ".px", ".csv")
_LOCK_FILES = frozenset({"paradox.lck", "pdoxusrs.lck", "pdoxusrs.net"})


def _default_tcp_probe(host: str, port: int, _db_path: str) -> Tuple[bool, bool]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.4)
            ok = sock.connect_ex((host, int(port))) == 0
            return ok, ok
    except OSError:
        return False, False


def detect_firebird_mode(
    db_path: str,
    host: str = "127.0.0.1",
    shared_port: int = 3050,
    oem_running: bool = False,
    probe_fn: Optional[Callable[[str, int, str], Tuple[bool, bool]]] = None,
) -> str:
    """
    Detecta se o banco Firebird atende em modo servidor compartilhado (3050)
    ou requer ciclo exclusivo fecha/grava/reabre (EXCLUSIVE_CYCLE).
    """
    checker = probe_fn or _default_tcp_probe
    try:
        tcp_open, can_attach = checker(host, shared_port, db_path)
    except Exception:
        return FB_MODE_EXCLUSIVE_CYCLE
    if tcp_open and can_attach:
        return FB_MODE_CONCURRENT_3050
    return FB_MODE_EXCLUSIVE_CYCLE


def _collect_app_backup_targets(app: models.AppStationBinding) -> List[str]:
    targets: List[str] = []
    if app.db_kind == "firebird_file":
        if app.db_path and os.path.isfile(app.db_path):
            targets.append(app.db_path)
    elif app.db_kind == "paradox_file":
        for d in (os.path.dirname(app.db_path) if app.db_path else "", app.aux_dir or ""):
            if d and os.path.isdir(d):
                for entry in sorted(os.listdir(d)):
                    low = entry.lower()
                    if low in _LOCK_FILES:
                        continue
                    if low.endswith(_PARADOX_SNAPSHOT_EXTS) or ".xg" in low or ".yg" in low:
                        fp = os.path.join(d, entry)
                        if os.path.isfile(fp):
                            targets.append(fp)
    elif app.db_kind in ("duf_dir", "netbrake_dir"):
        if app.db_path and os.path.isdir(app.db_path):
            for entry in sorted(os.listdir(app.db_path)):
                low = entry.lower()
                if low in _LOCK_FILES:
                    continue
                if low.endswith((".db", ".px", ".duf", ".sqlite", ".ini")) or ".xg" in low or ".yg" in low:
                    fp = os.path.join(app.db_path, entry)
                    if os.path.isfile(fp):
                        targets.append(fp)
    return targets


def create_prewrite_backup(
    app_id: str,
    db_paths: Sequence[str],
    backup_root: str,
    max_keep: int = 30,
) -> str:
    """
    Cria backup ZIP datado com manifest JSON interno mapeando cada arquivo original
    para restauração atômica, aplicando rotação mantendo até `max_keep` arquivos.
    """
    app_dir = os.path.join(os.path.abspath(backup_root), str(app_id).upper())
    os.makedirs(app_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    ms = int((time.time() % 1) * 1000)
    zip_name = f"{app_id}_{ts}_{ms:03d}.zip"
    zip_path = os.path.join(app_dir, zip_name)
    tmp_zip = f"{zip_path}.{os.getpid()}.tmp"

    manifest: List[Dict[str, str]] = []
    seen_arc: set = set()
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for idx, src in enumerate(db_paths):
            if not src or not os.path.isfile(src):
                continue
            abs_src = os.path.abspath(src)
            arc = f"files/{idx:04d}_{os.path.basename(abs_src)}"
            while arc in seen_arc:
                arc = f"files/{idx:04d}_{len(seen_arc)}_{os.path.basename(abs_src)}"
            seen_arc.add(arc)
            try:
                zf.write(abs_src, arcname=arc)
                manifest.append({"arcname": arc, "original_path": abs_src})
            except OSError:
                continue
        zf.writestr("manifest.json", json.dumps({"app_id": app_id, "created_at": time.time(), "files": manifest}, indent=2))

    os.replace(tmp_zip, zip_path)

    # Rotação por mtime/nome
    if max_keep > 0:
        existing = sorted(
            [os.path.join(app_dir, f) for f in os.listdir(app_dir) if f.lower().endswith(".zip")],
            key=lambda p: (os.path.getmtime(p), p),
        )
        excess = len(existing) - int(max_keep)
        for old_zip in existing[: max(0, excess)]:
            try:
                os.unlink(old_zip)
            except OSError:
                pass
    return zip_path


def restore_backup_zip(zip_path: str) -> Dict[str, Any]:
    """Restaura atomicamente todos os arquivos registrados no manifest.json do backup ZIP."""
    if not zip_path or not os.path.isfile(zip_path):
        return {"ok": False, "error": f"Arquivo de backup inexistente: {zip_path}", "restored": []}

    restored: List[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        if "manifest.json" not in zf.namelist():
            return {"ok": False, "error": "Backup ZIP sem manifest.json.", "restored": []}
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        for entry in manifest.get("files", []):
            arc = entry.get("arcname")
            dst = entry.get("original_path")
            if not arc or not dst or arc not in zf.namelist():
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp_dst = f"{dst}.restore.{os.getpid()}.tmp"
            with zf.open(arc, "r") as src_f, open(tmp_dst, "wb") as out_f:
                shutil.copyfileobj(src_f, out_f, length=65536)
            os.replace(tmp_dst, dst)
            restored.append(dst)
    return {"ok": True, "restored": restored, "zip_path": zip_path}


def _is_snapshot_copyable(filename: str) -> bool:
    low = filename.lower()
    if low in _LOCK_FILES:
        return False
    return low.endswith(_PARADOX_SNAPSHOT_EXTS) or ".xg" in low or ".yg" in low


def refresh_paradox_snapshot(
    app_id: str,
    source_dirs: Dict[str, str],
    snapshot_root: str,
) -> Dict[str, Any]:
    """
    Copia somente leitura os arquivos Paradox/CSV para um diretório de snapshot isolado,
    ignorando arquivos .LCK/.NET.
    """
    app_root = os.path.join(os.path.abspath(snapshot_root), str(app_id).upper())
    os.makedirs(app_root, exist_ok=True)
    result_dirs: Dict[str, str] = {}
    copied_count = 0

    for key, src_dir in source_dirs.items():
        if not src_dir or not os.path.isdir(src_dir):
            continue
        live_dir = os.path.join(app_root, key)
        stage_dir = os.path.join(app_root, f".{key}.stage.{os.getpid()}")
        old_dir = os.path.join(app_root, f".{key}.old.{os.getpid()}")
        shutil.rmtree(stage_dir, ignore_errors=True)
        shutil.rmtree(old_dir, ignore_errors=True)
        os.makedirs(stage_dir, exist_ok=True)

        for entry in os.listdir(src_dir):
            if not _is_snapshot_copyable(entry):
                continue
            src_fp = os.path.join(src_dir, entry)
            if os.path.isfile(src_fp):
                shutil.copy2(src_fp, os.path.join(stage_dir, entry))
                copied_count += 1

        if os.path.isdir(live_dir):
            try:
                os.replace(live_dir, old_dir)
            except OSError:
                shutil.rmtree(live_dir, ignore_errors=True)
        os.replace(stage_dir, live_dir)
        shutil.rmtree(old_dir, ignore_errors=True)
        result_dirs[key] = live_dir

    return {"ok": True, "app_id": app_id, "dirs": result_dirs, "copied_files": copied_count}


class OemWriteCoordinator:
    """
    Árbitro central de escrita na estação: coordena travas por app_id,
    detector de ociosidade OEM, fechamento gracioso, backup ZIP, rollback e snapshot RO.
    """

    def __init__(
        self,
        app_bindings: Dict[str, models.AppStationBinding],
        idle_detector: idle_mod.OemIdleDetector,
        desktop_bridge: Any,
        backup_root: str,
        snapshot_root: str,
        firebird_probe_fn: Optional[Callable[[str, int, str], Tuple[bool, bool]]] = None,
        reload_snapshot_fn: Optional[Callable[[str, Dict[str, str]], None]] = None,
        close_timeout_sec: float = 15.0,
        poll_close_interval_sec: float = 0.3,
        max_backups_keep: int = 30,
        users_root: Optional[str] = None,
    ) -> None:
        self.app_bindings = dict(app_bindings)
        self.idle_detector = idle_detector
        self.desktop_bridge = desktop_bridge
        self.backup_root = os.path.abspath(backup_root)
        self.snapshot_root = os.path.abspath(snapshot_root)
        self.firebird_probe_fn = firebird_probe_fn
        self.reload_snapshot_fn = reload_snapshot_fn
        self.close_timeout_sec = float(close_timeout_sec)
        self.poll_close_interval_sec = float(poll_close_interval_sec)
        self.max_backups_keep = int(max_backups_keep)
        self.users_root = users_root

        self._app_locks: Dict[str, threading.Lock] = {aid: threading.Lock() for aid in self.app_bindings}
        self._state_lock = threading.Lock()
        self._active_writes: Dict[str, bool] = {}

    def _get_lock(self, app_id: str) -> threading.Lock:
        with self._state_lock:
            if app_id not in self._app_locks:
                self._app_locks[app_id] = threading.Lock()
            return self._app_locks[app_id]

    def is_write_in_progress(self, app_id: str) -> bool:
        with self._state_lock:
            return bool(self._active_writes.get(app_id, False))

    @staticmethod
    def _watch_paths(app: models.AppStationBinding) -> List[str]:
        paths: List[str] = []
        if app.db_path:
            if os.path.isdir(app.db_path):
                paths.append(app.db_path)
            else:
                paths.append(app.db_path)
                parent = os.path.dirname(app.db_path)
                if parent:
                    paths.append(parent)
        if app.aux_dir:
            paths.append(app.aux_dir)
        return paths

    @staticmethod
    def _resolve_reopen_exe(app: models.AppStationBinding, tree: Sequence[Dict[str, Any]]) -> Optional[str]:
        for node in tree:
            ep = str(node.get("exe_path") or "").strip()
            if ep and os.path.isfile(ep):
                return ep
        for cand in app.oem.launch_candidates:
            if cand and os.path.isfile(cand):
                return cand
        return None

    def _has_active_paradox_locks(self, app: models.AppStationBinding) -> bool:
        for wp in self._watch_paths(app):
            d = wp if os.path.isdir(wp) else os.path.dirname(wp)
            if not d or not os.path.isdir(d):
                continue
            try:
                for fn in os.listdir(d):
                    if fn.lower() in ("paradox.lck", "pdoxusrs.lck"):
                        return True
            except OSError:
                pass
        return False

    def _refresh_paradox_if_needed(self, app: models.AppStationBinding) -> None:
        if not app.supports_ro_snapshot:
            return
        dirs: Dict[str, str] = {}
        if app.db_kind == "netbrake_dir" and app.db_path and os.path.isdir(app.db_path):
            dirs["db_dir"] = app.db_path
        elif app.db_path:
            db_dir = app.db_path if os.path.isdir(app.db_path) else os.path.dirname(app.db_path)
            if db_dir and os.path.isdir(db_dir):
                dirs["db_dir"] = db_dir
            if app.aux_dir and os.path.isdir(app.aux_dir):
                dirs["aux_dir"] = app.aux_dir
        if not dirs:
            return
        snap = refresh_paradox_snapshot(app.app_id, dirs, self.snapshot_root)
        if self.reload_snapshot_fn and snap.get("ok"):
            try:
                self.reload_snapshot_fn(app.app_id, snap.get("dirs") or {})
            except Exception:
                pass

    def run_coordinated_write(
        self,
        app_id: str,
        write_fn: Callable[[], Dict[str, Any]],
        validate_fn: Optional[Callable[[], bool]] = None,
        is_file_replace: bool = False,
        target_backup_files: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        app = self.app_bindings.get(app_id)
        if app is None:
            return models.make_error(models.ERR_VALIDATION_ERROR, f"App desconhecido: {app_id}")

        lock = self._get_lock(app_id)
        with lock:
            with self._state_lock:
                self._active_writes[app_id] = True
            try:
                return self._execute_locked(
                    app,
                    write_fn=write_fn,
                    validate_fn=validate_fn,
                    is_file_replace=is_file_replace,
                    target_backup_files=target_backup_files,
                )
            finally:
                with self._state_lock:
                    self._active_writes[app_id] = False

    def _execute_locked(
        self,
        app: models.AppStationBinding,
        write_fn: Callable[[], Dict[str, Any]],
        validate_fn: Optional[Callable[[], bool]],
        is_file_replace: bool,
        target_backup_files: Optional[Sequence[str]],
    ) -> Dict[str, Any]:
        # 0. Checagem UAC VirtualStore (crítico em L2_NETBRAKE / Program Files)
        if app.db_kind == "netbrake_dir":
            vs = idle_mod.check_virtualstore_conflict(app.db_path, users_root=self.users_root)
            if vs.get("conflict"):
                return models.make_error(
                    models.ERR_VIRTUALSTORE_CONFLICT_BLOCKED,
                    vs["message"],
                    {"app_id": app.app_id, "virtualstore_paths": vs.get("virtualstore_paths", [])},
                )

        # 1. Determinar estratégia conforme motor de banco
        requires_close = bool(app.requires_oem_close_for_write)
        fb_mode: Optional[str] = None
        if app.db_kind == "duf_dir" and not is_file_replace:
            requires_close = False
        elif app.db_kind == "duf_dir" and is_file_replace:
            # Substituição direta de arquivo em db_dir ainda respeita ociosidade ou backup, sem derrubar DUO se atômico
            requires_close = False
        elif app.db_kind == "firebird_file":
            if is_file_replace:
                fb_mode = FB_MODE_EXCLUSIVE_CYCLE
                requires_close = True
            else:
                fb_mode = detect_firebird_mode(app.db_path, probe_fn=self.firebird_probe_fn)
                requires_close = fb_mode != FB_MODE_CONCURRENT_3050

        watch_paths = self._watch_paths(app)
        backup_targets = list(target_backup_files) if target_backup_files else _collect_app_backup_targets(app)

        # 2. Modo concorrente / atômico (DUO e Firebird 3050 compartilhado)
        if not requires_close:
            backup_zip = create_prewrite_backup(app.app_id, backup_targets, self.backup_root, self.max_backups_keep)
            try:
                res = write_fn()
                val_ok = True if validate_fn is None else bool(validate_fn())
                if not val_ok:
                    restore_backup_zip(backup_zip)
                    out = models.make_error(
                        models.ERR_DB_UNAVAILABLE,
                        f"Validação pós-escrita falhou para {app.app_id}; backup restaurado.",
                        {"app_id": app.app_id, "backup_zip": backup_zip},
                    )
                    out["rolled_back"] = True
                    return out
                if isinstance(res, dict):
                    res.setdefault("ok", True)
                    res["backup_zip"] = backup_zip
                    if fb_mode:
                        res["firebird_mode"] = fb_mode
                return res
            except Exception as exc:
                restore_backup_zip(backup_zip)
                out = models.make_error(
                    models.ERR_INTERNAL_ERROR,
                    f"Erro durante gravação em {app.app_id}: {exc}",
                    {"app_id": app.app_id, "backup_zip": backup_zip},
                )
                out["rolled_back"] = True
                return out

        # 3. Modo janela estrita (Paradox / Firebird EXCLUSIVE_CYCLE)
        idle_eval = self.idle_detector.evaluate(app.app_id, app.oem, watch_paths)
        if not idle_eval.get("safe_to_close"):
            err_code = models.oem_state_to_error_code(idle_eval.get("state", models.OEM_UNKNOWN_BLOCKED))
            return models.make_error(
                err_code,
                "; ".join(idle_eval.get("reasons") or ["Software OEM não está ocioso para gravação segura."]),
                {"app_id": app.app_id, "oem_state": idle_eval.get("state"), "idle": idle_eval},
            )

        was_running = bool(idle_eval.get("oem_running"))
        pids = list(idle_eval.get("pids") or [])
        reopen_exe = self._resolve_reopen_exe(app, idle_eval.get("tree") or [])

        # Backup pré-escrita obrigatório antes de fechar/tocar no banco
        backup_zip = create_prewrite_backup(app.app_id, backup_targets, self.backup_root, self.max_backups_keep)

        if was_running:
            close_res = self.desktop_bridge.close_oem(pids)
            if not close_res.get("ok"):
                return models.make_error(
                    models.ERR_OEM_CLOSE_TIMEOUT,
                    f"Falha ao solicitar encerramento gracioso do OEM ({app.app_id}).",
                    {"app_id": app.app_id, "close_result": close_res},
                )
            deadline = time.monotonic() + self.close_timeout_sec
            exited = False
            while time.monotonic() < deadline:
                cur_tree = self.idle_detector.probe.find_oem_process_tree(app.oem.exe_names)
                lck_busy = self._has_active_paradox_locks(app) if app.db_kind in ("paradox_file", "netbrake_dir") else False
                if not cur_tree and not lck_busy:
                    exited = True
                    break
                time.sleep(self.poll_close_interval_sec)
            if not exited:
                return models.make_error(
                    models.ERR_OEM_CLOSE_TIMEOUT,
                    f"OEM de {app.app_id} não encerrou em {self.close_timeout_sec:.0f}s (abortado sem kill forçado).",
                    {"app_id": app.app_id, "pids": pids},
                )

        rolled_back = False
        write_error: Optional[Dict[str, Any]] = None
        res: Dict[str, Any] = {}
        try:
            res = write_fn()
            val_ok = True if validate_fn is None else bool(validate_fn())
            if not val_ok:
                restore_backup_zip(backup_zip)
                rolled_back = True
                write_error = models.make_error(
                    models.ERR_DB_UNAVAILABLE,
                    f"Validação pós-escrita falhou para {app.app_id}; backup restaurado.",
                    {"app_id": app.app_id, "backup_zip": backup_zip},
                )
        except Exception as exc:
            restore_backup_zip(backup_zip)
            rolled_back = True
            write_error = models.make_error(
                models.ERR_INTERNAL_ERROR,
                f"Falha ao gravar em {app.app_id}: {exc}",
                {"app_id": app.app_id, "backup_zip": backup_zip},
            )

        # Atualiza snapshot read-only já com banco consistente (pós-escrita ou pós-rollback)
        self._refresh_paradox_if_needed(app)

        # Reabre OEM no contexto da sessão se estava rodando antes da gravação
        reopen_failed = False
        reopen_info: Optional[Dict[str, Any]] = None
        if was_running:
            if reopen_exe:
                reopen_info = self.desktop_bridge.reopen_oem(reopen_exe, cwd=os.path.dirname(reopen_exe))
                reopen_failed = not bool(reopen_info.get("ok"))
            else:
                reopen_failed = True
                reopen_info = {"ok": False, "error": "Executável OEM para reabertura não localizado."}

        if write_error is not None:
            write_error["rolled_back"] = rolled_back
            write_error["oem_reopened"] = was_running and (not reopen_failed)
            write_error["oem_reopen_failed"] = reopen_failed
            return write_error

        if isinstance(res, dict):
            res.setdefault("ok", True)
            res["backup_zip"] = backup_zip
            res["was_running"] = was_running
            res["oem_reopened"] = was_running and (not reopen_failed)
            res["oem_reopen_failed"] = reopen_failed
            if reopen_info is not None:
                res["reopen_info"] = reopen_info
            if fb_mode:
                res["firebird_mode"] = fb_mode
        return res
