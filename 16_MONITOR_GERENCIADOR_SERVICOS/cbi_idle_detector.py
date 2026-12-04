# -*- coding: utf-8 -*-
"""
cbi_idle_detector.py — Detector Conservador (Fail-Closed) de Ociosidade OEM em 5 Camadas,
Monitoramento Completo da Árvore de Processos Filhos e Detecção de UAC VirtualStore.

100% Python 3.11 stdlib. Compatível com Windows 10/11 (Win32 ctypes) e Linux (testes/mocks).
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import cbi_network_models as models

_IS_WINDOWS = sys.platform.startswith("win")

_WATCH_DATA_EXTS = (".db", ".px", ".fdb", ".gdb", ".duf", ".csv", ".ini")
_LOCK_FILENAMES = frozenset({"paradox.lck", "pdoxusrs.lck", "pdoxusrs.net"})


def check_virtualstore_conflict(
    prod_dir: str,
    users_root: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Detecta arquivos .DB/.PX duplicados em %LOCALAPPDATA%\\VirtualStore\\Program Files\\...
    que causam split-brain silencioso quando software legado roda sem elevação UAC.
    """
    norm_dir = str(prod_dir or "").strip().replace("/", "\\")
    rel_tail = ""
    if len(norm_dir) >= 3 and norm_dir[1:3] == ":\\":
        rel_tail = norm_dir[3:].strip("\\")
    else:
        rel_tail = norm_dir.strip("\\")

    if not rel_tail:
        return {"conflict": False, "virtualstore_paths": [], "message": "Caminho não aplicável."}

    low_tail = rel_tail.lower()
    if not (low_tail.startswith("program files") or low_tail.startswith("arquivos de programas")):
        return {"conflict": False, "virtualstore_paths": [], "message": "Diretório fora de Program Files."}

    base_users = users_root or (os.path.join(os.environ.get("SystemDrive", "C:") + "\\", "Users") if _IS_WINDOWS else "")
    if not base_users or not os.path.isdir(base_users):
        return {"conflict": False, "virtualstore_paths": [], "message": "Pasta Users inacessível."}

    found_files: List[str] = []
    parts = [p for p in rel_tail.split("\\") if p]
    try:
        for user_entry in os.listdir(base_users):
            user_dir = os.path.join(base_users, user_entry)
            if not os.path.isdir(user_dir):
                continue
            cand = os.path.join(user_dir, "AppData", "Local", "VirtualStore", *parts)
            if os.path.isdir(cand):
                for fn in os.listdir(cand):
                    if fn.lower().endswith((".db", ".px", ".xg0", ".yg0", ".fdb", ".gdb")):
                        found_files.append(os.path.join(cand, fn))
    except OSError as exc:
        return {
            "conflict": True,
            "virtualstore_paths": found_files,
            "message": f"Erro ao verificar VirtualStore: {exc}",
        }

    if found_files:
        return {
            "conflict": True,
            "virtualstore_paths": sorted(found_files),
            "message": (
                f"Conflito UAC VirtualStore detectado ({len(found_files)} arquivo(s)). "
                "Consolide os bancos na pasta oficial e ajuste ACL antes de gravar."
            ),
        }
    return {"conflict": False, "virtualstore_paths": [], "message": "Nenhum conflito VirtualStore."}


def inspect_file_activity(
    watch_paths: Sequence[str],
    idle_file_sec: int = 20,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Camada 3: verifica modificações recentes (mtime) em arquivos de dados/config
    e presença/atividade de locks Paradox (PARADOX.LCK / PDOXUSRS.LCK).
    """
    cur_now = time.time() if now is None else float(now)
    newest_age: Optional[float] = None
    recent_files: List[str] = []
    lock_files: List[str] = []

    def _scan_file(fp: str) -> None:
        nonlocal newest_age
        try:
            st = os.stat(fp)
        except OSError:
            return
        fn_low = os.path.basename(fp).lower()
        age = max(0.0, cur_now - float(st.st_mtime))
        if fn_low in _LOCK_FILENAMES:
            lock_files.append(fp)
            if newest_age is None or age < newest_age:
                newest_age = age
            if age < idle_file_sec:
                recent_files.append(fp)
            return
        if fn_low.endswith(_WATCH_DATA_EXTS) or ".xg" in fn_low or ".yg" in fn_low:
            if newest_age is None or age < newest_age:
                newest_age = age
            if age < idle_file_sec:
                recent_files.append(fp)

    for p in watch_paths:
        if not p:
            continue
        if os.path.isfile(p):
            _scan_file(p)
        elif os.path.isdir(p):
            try:
                for entry in os.listdir(p):
                    full = os.path.join(p, entry)
                    if os.path.isfile(full):
                        _scan_file(full)
            except OSError:
                return {
                    "ok": False,
                    "recent_activity": True,
                    "recent_files": [],
                    "lock_files": [],
                    "min_age_sec": 0.0,
                    "error": f"Falha ao inspecionar diretório {p}",
                }

    return {
        "ok": True,
        "recent_activity": bool(recent_files),
        "recent_files": recent_files,
        "lock_files": lock_files,
        "min_age_sec": newest_age,
    }


class SystemProcessProbe:
    """
    Coletor de processos e sessões do SO.
    Encapsula chamadas Win32 para permitir execução determinística em testes Linux.
    """

    def has_active_interactive_session(self) -> bool:
        if not _IS_WINDOWS:
            return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        try:
            wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)

            class WTS_SESSION_INFOW(ctypes.Structure):
                _fields_ = [
                    ("SessionId", ctypes.c_ulong),
                    ("pWinStationName", ctypes.c_wchar_p),
                    ("State", ctypes.c_int),
                ]

            p_info = ctypes.POINTER(WTS_SESSION_INFOW)()
            count = ctypes.c_ulong(0)
            if not wtsapi32.WTSEnumerateSessionsW(0, 0, 1, ctypes.byref(p_info), ctypes.byref(count)):
                return True  # fail-safe: assume interativo se falhar
            try:
                WTSActive = 0
                for idx in range(count.value):
                    if p_info[idx].State == WTSActive and p_info[idx].SessionId > 0:
                        return True
                return False
            finally:
                wtsapi32.WTSFreeMemory(p_info)
        except Exception:
            return True

    def _snapshot_all_processes(self) -> List[Dict[str, Any]]:
        if _IS_WINDOWS:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                TH32CS_SNAPPROCESS = 0x00000002
                MAX_PATH = 260

                class PROCESSENTRY32W(ctypes.Structure):
                    _fields_ = [
                        ("dwSize", ctypes.c_ulong),
                        ("cntUsage", ctypes.c_ulong),
                        ("th32ProcessID", ctypes.c_ulong),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", ctypes.c_ulong),
                        ("cntThreads", ctypes.c_ulong),
                        ("th32ParentProcessID", ctypes.c_ulong),
                        ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", ctypes.c_ulong),
                        ("szExeFile", ctypes.c_wchar * MAX_PATH),
                    ]

                snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
                if snap == ctypes.c_void_p(-1).value:
                    return []
                out: List[Dict[str, Any]] = []
                try:
                    entry = PROCESSENTRY32W()
                    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                    if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                        while True:
                            out.append(
                                {
                                    "pid": int(entry.th32ProcessID),
                                    "ppid": int(entry.th32ParentProcessID),
                                    "name": str(entry.szExeFile),
                                    "exe_path": "",
                                }
                            )
                            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                                break
                finally:
                    kernel32.CloseHandle(snap)
                return out
            except Exception:
                return []
        else:
            # Linux /proc fallback
            out = []
            try:
                for name in os.listdir("/proc"):
                    if not name.isdigit():
                        continue
                    pid = int(name)
                    try:
                        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="ignore") as fh:
                            st = fh.read()
                        rp = st.rfind(")")
                        lp = st.find("(")
                        comm = st[lp + 1 : rp] if lp != -1 and rp != -1 else ""
                        parts = st[rp + 2 :].split()
                        ppid = int(parts[1]) if len(parts) > 1 else 0
                        out.append({"pid": pid, "ppid": ppid, "name": comm, "exe_path": ""})
                    except Exception:
                        continue
            except Exception:
                pass
            return out

    def find_oem_process_tree(self, exe_names: Sequence[str]) -> List[Dict[str, Any]]:
        targets = {str(e).strip().lower() for e in exe_names if e}
        if not targets:
            return []
        procs = self._snapshot_all_processes()
        roots = [p for p in procs if p["name"].lower() in targets]
        if not roots:
            return []
        by_ppid: Dict[int, List[Dict[str, Any]]] = {}
        for p in procs:
            by_ppid.setdefault(p["ppid"], []).append(p)

        seen = set()
        tree: List[Dict[str, Any]] = []
        queue = list(roots)
        while queue:
            cur = queue.pop(0)
            pid = cur["pid"]
            if pid in seen:
                continue
            seen.add(pid)
            tree.append(cur)
            for child in by_ppid.get(pid, []):
                if child["pid"] not in seen:
                    queue.append(child)
        return tree

    def _read_win_proc_times_and_io(self, pid: int) -> Optional[Tuple[int, int]]:
        if not _IS_WINDOWS:
            return None
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return None
            try:
                ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                if not kernel32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                    return None
                cpu_100ns = (
                    ((kt.dwHighDateTime << 32) | kt.dwLowDateTime)
                    + ((ut.dwHighDateTime << 32) | ut.dwLowDateTime)
                )
                ioc = IO_COUNTERS()
                io_bytes = 0
                if kernel32.GetProcessIoCounters(h, ctypes.byref(ioc)):
                    io_bytes = int(ioc.ReadTransferCount + ioc.WriteTransferCount)
                return cpu_100ns, io_bytes
            finally:
                kernel32.CloseHandle(h)
        except Exception:
            return None

    def sample_tree_cpu_io(self, pids: Sequence[int], interval_sec: float = 1.0) -> Tuple[float, int]:
        if not pids:
            return 0.0, 0
        if not _IS_WINDOWS:
            return 0.0, 0
        t0 = time.monotonic()
        s0: Dict[int, Tuple[int, int]] = {}
        for pid in pids:
            val = self._read_win_proc_times_and_io(pid)
            if val is not None:
                s0[pid] = val
        time.sleep(max(0.2, interval_sec))
        t1 = time.monotonic()
        dt = max(0.1, t1 - t0)
        cpu_count = max(1, os.cpu_count() or 1)
        total_cpu_100ns = 0
        total_io_bytes = 0
        for pid, (c0, io0) in s0.items():
            val1 = self._read_win_proc_times_and_io(pid)
            if val1 is not None:
                c1, io1 = val1
                total_cpu_100ns += max(0, c1 - c0)
                total_io_bytes += max(0, io1 - io0)
        cpu_pct = (total_cpu_100ns / 10_000_000.0) / (dt * cpu_count) * 100.0
        io_bps = int(total_io_bytes / dt)
        return round(cpu_pct, 2), io_bps


class OemIdleDetector:
    """
    Avaliador fail-closed em 5 camadas para decidir se o software OEM pode ser
    fechado com segurança sem interromper ensaios nem telas de configuração.
    """

    def __init__(
        self,
        probe: Optional[SystemProcessProbe] = None,
        helper_state_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        telemetry_max_age_sec: float = 10.0,
        cpu_sample_interval_sec: float = 1.0,
    ) -> None:
        self.probe = probe or SystemProcessProbe()
        self.helper_state_provider = helper_state_provider or (lambda: None)
        self.telemetry_max_age_sec = float(telemetry_max_age_sec)
        self.cpu_sample_interval_sec = float(cpu_sample_interval_sec)

    def evaluate(
        self,
        app_id: str,
        oem_profile: models.OemProfile,
        watch_paths: Sequence[str],
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        cur_now = time.time() if now is None else float(now)
        interactive = bool(self.probe.has_active_interactive_session())
        session_mode = "ACTIVE_USER" if interactive else "LOGIN_SCREEN"

        tree = self.probe.find_oem_process_tree(oem_profile.exe_names)
        pids = [int(p["pid"]) for p in tree]

        if not pids:
            return {
                "app_id": app_id,
                "state": models.OEM_CLOSED,
                "safe_to_close": True,
                "oem_running": False,
                "pids": [],
                "tree": [],
                "session_mode": session_mode,
                "layers": {"process": "no_oem_running"},
                "reasons": ["Nenhum processo OEM em execução."],
                "evaluated_at": cur_now,
            }

        # Camada 5 (pré-requisito obrigatório): telemetria do Auxiliar Desktop Session 1+
        telemetry = self.helper_state_provider()
        if not isinstance(telemetry, dict):
            return self._blocked(
                app_id,
                models.OEM_UNKNOWN_BLOCKED,
                pids,
                tree,
                session_mode,
                {"telemetry": "missing"},
                ["AuxiliarDesktopCBI indisponível com OEM ativo (regra fail-closed)."],
                cur_now,
            )

        t_ts = float(telemetry.get("timestamp") or 0.0)
        if (cur_now - t_ts) > self.telemetry_max_age_sec:
            return self._blocked(
                app_id,
                models.OEM_UNKNOWN_BLOCKED,
                pids,
                tree,
                session_mode,
                {"telemetry": "stale", "age_sec": round(cur_now - t_ts, 2)},
                ["Telemetria da sessão interativa expirada (>10s)."],
                cur_now,
            )

        if telemetry.get("error"):
            return self._blocked(
                app_id,
                models.OEM_UNKNOWN_BLOCKED,
                pids,
                tree,
                session_mode,
                {"telemetry": "error", "error": telemetry.get("error")},
                [f"Erro na coleta de telemetria: {telemetry.get('error')}"],
                cur_now,
            )

        # Camada 1: Inatividade de teclado/mouse do inspetor
        input_idle = telemetry.get("input_idle_sec")
        if input_idle is None:
            return self._blocked(
                app_id,
                models.OEM_UNKNOWN_BLOCKED,
                pids,
                tree,
                session_mode,
                {"input": "unavailable"},
                ["Tempo de inatividade de input indisponível."],
                cur_now,
            )
        if float(input_idle) < float(oem_profile.idle_input_sec):
            return self._blocked(
                app_id,
                models.OEM_BUSY_USER_INPUT,
                pids,
                tree,
                session_mode,
                {"input_idle_sec": float(input_idle), "required": oem_profile.idle_input_sec},
                [f"Inspetor ativo há {int(float(input_idle))}s (mínimo {oem_profile.idle_input_sec}s)."],
                cur_now,
            )

        # Camada 2: Títulos de janelas e modais de toda a árvore OEM
        pid_set = set(pids)
        all_windows = [w for w in (telemetry.get("windows") or []) if int(w.get("pid", -1)) in pid_set]
        blocked_kws = tuple(k.lower() for k in (oem_profile.blocked_window_keywords or ()))
        safe_titles = tuple(s.lower() for s in (oem_profile.safe_window_titles or ()) if s)

        for win in all_windows:
            title = str(win.get("title") or "")
            t_low = title.lower()
            if win.get("has_modal_child"):
                return self._blocked(
                    app_id,
                    models.OEM_TESTING_ACTIVE,
                    pids,
                    tree,
                    session_mode,
                    {"window": win},
                    [f"Janela modal filha aberta no OEM ('{title}')."],
                    cur_now,
                )
            for kw in blocked_kws:
                if kw and kw in t_low:
                    is_cfg = any(ck in t_low for ck in models.CONFIG_WINDOW_KEYWORDS)
                    state = models.OEM_CONFIGURING if is_cfg else models.OEM_TESTING_ACTIVE
                    return self._blocked(
                        app_id,
                        state,
                        pids,
                        tree,
                        session_mode,
                        {"window": win, "matched_keyword": kw},
                        [f"Janela OEM bloqueada ('{title}' contém '{kw}')."],
                        cur_now,
                    )
            if safe_titles and title and not any(st in t_low for st in safe_titles):
                return self._blocked(
                    app_id,
                    models.OEM_TESTING_ACTIVE,
                    pids,
                    tree,
                    session_mode,
                    {"window": win},
                    [f"Janela OEM '{title}' fora da lista de telas seguras ociosas."],
                    cur_now,
                )

        # Camada 3: Atividade recente de arquivos / locks
        file_act = inspect_file_activity(watch_paths, idle_file_sec=oem_profile.idle_file_sec, now=cur_now)
        if not file_act.get("ok"):
            return self._blocked(
                app_id,
                models.OEM_UNKNOWN_BLOCKED,
                pids,
                tree,
                session_mode,
                {"files": file_act},
                [file_act.get("error") or "Erro ao verificar arquivos."],
                cur_now,
            )
        if file_act.get("recent_activity"):
            return self._blocked(
                app_id,
                models.OEM_BUSY_IO,
                pids,
                tree,
                session_mode,
                {"files": file_act},
                [f"Arquivo(s) modificado(s) recentemente (<{oem_profile.idle_file_sec}s)."],
                cur_now,
            )

        # Camada 4: CPU e I/O agregado da árvore inteira de processos
        try:
            cpu_pct, io_bps = self.probe.sample_tree_cpu_io(pids, interval_sec=self.cpu_sample_interval_sec)
        except Exception as exc:
            return self._blocked(
                app_id,
                models.OEM_UNKNOWN_BLOCKED,
                pids,
                tree,
                session_mode,
                {"cpu_io_error": str(exc)},
                [f"Erro ao amostrar CPU/IO OEM: {exc}"],
                cur_now,
            )

        if float(cpu_pct) >= float(oem_profile.max_cpu_pct) or int(io_bps) >= int(oem_profile.max_io_bytes):
            return self._blocked(
                app_id,
                models.OEM_TESTING_ACTIVE,
                pids,
                tree,
                session_mode,
                {"cpu_pct": cpu_pct, "io_bps": io_bps},
                [f"Processo OEM em atividade (CPU={cpu_pct}%, IO={io_bps} B/s)."],
                cur_now,
            )

        return {
            "app_id": app_id,
            "state": models.OEM_IDLE_SAFE,
            "safe_to_close": True,
            "oem_running": True,
            "pids": pids,
            "tree": tree,
            "session_mode": session_mode,
            "layers": {
                "input_idle_sec": float(input_idle),
                "windows_checked": len(all_windows),
                "files": file_act,
                "cpu_pct": cpu_pct,
                "io_bps": io_bps,
            },
            "reasons": ["Todas as 5 camadas aprovaram ociosidade segura."],
            "evaluated_at": cur_now,
        }

    @staticmethod
    def _blocked(
        app_id: str,
        state: str,
        pids: List[int],
        tree: List[Dict[str, Any]],
        session_mode: str,
        layers: Dict[str, Any],
        reasons: List[str],
        evaluated_at: float,
    ) -> Dict[str, Any]:
        return {
            "app_id": app_id,
            "state": state,
            "safe_to_close": False,
            "oem_running": True,
            "pids": pids,
            "tree": tree,
            "session_mode": session_mode,
            "layers": layers,
            "reasons": reasons,
            "evaluated_at": evaluated_at,
        }
