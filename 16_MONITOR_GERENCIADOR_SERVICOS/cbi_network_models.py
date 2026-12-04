# -*- coding: utf-8 -*-
"""
cbi_network_models.py — Modelos de Rede, Topologia das 5 Estações,
Estados OEM e Contratos de Erro do Ecossistema CBI (100% Python stdlib).
"""

from __future__ import annotations

import copy
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

_IS_WINDOWS = sys.platform.startswith("win")

HUB_DEFAULT_PORT = 8790
AGENT_DEFAULT_PORT = 8791
DESKTOP_HELPER_DEFAULT_PORT = 8792

# Estados da máquina de estados OEM
OEM_CLOSED = "CLOSED"
OEM_IDLE_SAFE = "IDLE_SAFE"
OEM_TESTING_ACTIVE = "TESTING_ACTIVE"
OEM_CONFIGURING = "CONFIGURING"
OEM_BUSY_IO = "BUSY_IO"
OEM_BUSY_USER_INPUT = "BUSY_USER_INPUT"
OEM_UNKNOWN_BLOCKED = "UNKNOWN_BLOCKED"
OEM_PAUSED_FOR_WRITE = "PAUSED_FOR_WRITE"
OEM_VIRTUALSTORE_BLOCKED = "VIRTUALSTORE_CONFLICT_BLOCKED"

OEM_SAFE_TO_WRITE_STATES = frozenset({OEM_CLOSED, OEM_IDLE_SAFE})

# Códigos padronizados de erro (Hub & Agentes)
ERR_UNAUTHORIZED = "UNAUTHORIZED"
ERR_INVALID_SIGNATURE = "INVALID_SIGNATURE"
ERR_VALIDATION_ERROR = "VALIDATION_ERROR"
ERR_STATION_OFFLINE = "STATION_OFFLINE"
ERR_STATION_OFFLINE_LOCAL_ONLY = "STATION_OFFLINE_LOCAL_ONLY"
ERR_DB_UNAVAILABLE = "DB_UNAVAILABLE"
ERR_VIRTUALSTORE_CONFLICT_BLOCKED = "VIRTUALSTORE_CONFLICT_BLOCKED"
ERR_OEM_BUSY_TESTING = "OEM_BUSY_TESTING"
ERR_OEM_BUSY_CONFIGURING = "OEM_BUSY_CONFIGURING"
ERR_OEM_IDLE_UNKNOWN = "OEM_IDLE_UNKNOWN"
ERR_OEM_CLOSE_TIMEOUT = "OEM_CLOSE_TIMEOUT"
ERR_LICENSE_REQUIRED = "LICENSE_REQUIRED"
ERR_LOCK_BUSY = "LOCK_BUSY"
ERR_CONFLICT = "CONFLICT"
ERR_IDEMPOTENCY_PAYLOAD_MISMATCH = "IDEMPOTENCY_PAYLOAD_MISMATCH"
ERR_PATH_FORBIDDEN = "PATH_FORBIDDEN"
ERR_PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
ERR_INTERNAL_ERROR = "INTERNAL_ERROR"

DEFAULT_BLOCKED_WINDOW_KEYWORDS: Tuple[str, ...] = (
    "ensaio",
    "medição",
    "medicao",
    "aceleração",
    "aceleracao",
    "calibração",
    "calibracao",
    "configuração",
    "configuracao",
    "config",
    "parâmetros",
    "parametros",
    "teste",
    "imprimindo",
    "salvando",
    "aguarde",
    "relatório",
    "relatorio",
)

CONFIG_WINDOW_KEYWORDS: Tuple[str, ...] = (
    "calibração",
    "calibracao",
    "configuração",
    "configuracao",
    "config",
    "parâmetros",
    "parametros",
)


def make_error(
    code: str,
    message: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Constrói payload único de erro padronizado (Hub e Agentes)."""
    return {
        "ok": False,
        "error": {
            "code": str(code),
            "message": str(message),
            "details": dict(details or {}),
        },
    }


def oem_state_to_error_code(oem_state: str) -> str:
    if oem_state == OEM_CONFIGURING:
        return ERR_OEM_BUSY_CONFIGURING
    if oem_state == OEM_VIRTUALSTORE_BLOCKED:
        return ERR_VIRTUALSTORE_CONFLICT_BLOCKED
    if oem_state == OEM_UNKNOWN_BLOCKED:
        return ERR_OEM_IDLE_UNKNOWN
    return ERR_OEM_BUSY_TESTING


@dataclass
class OemProfile:
    exe_names: Tuple[str, ...]
    launch_candidates: Tuple[str, ...]
    idle_input_sec: int = 45
    idle_file_sec: int = 20
    max_cpu_pct: float = 2.0
    max_io_bytes: int = 4096
    safe_window_titles: Tuple[str, ...] = ()
    blocked_window_keywords: Tuple[str, ...] = DEFAULT_BLOCKED_WINDOW_KEYWORDS


@dataclass
class FileRootRule:
    id: str
    label: str
    path: str
    kind: str = "aux_dir"  # "db_dir" | "aux_dir"
    allow_upload: bool = True
    app_id: Optional[str] = None


@dataclass
class AppStationBinding:
    app_id: str
    service_id: str
    name: str
    port: int
    db_kind: str  # firebird_file | paradox_file | duf_dir | netbrake_dir
    db_path: str
    aux_dir: Optional[str]
    oem: OemProfile
    supports_ro_snapshot: bool = False
    requires_oem_close_for_write: bool = False


@dataclass
class StationConfig:
    station_id: str
    name: str
    host: str
    agent_port: int = AGENT_DEFAULT_PORT
    mode: str = "LOCAL"  # LOCAL | REMOTE
    enabled: bool = True
    apps: List[AppStationBinding] = field(default_factory=list)
    file_roots: List[FileRootRule] = field(default_factory=list)


def _build_default_stations() -> Dict[str, StationConfig]:
    pc01 = StationConfig(
        station_id="PC01",
        name="Computador 01 (Ruído Workflex + Gases Multigás)",
        host="127.0.0.1",
        apps=[
            AppStationBinding(
                app_id="AP01",
                service_id="01_ruido_workflex",
                name="01. Editor de Ruído — Workflex DecFlex 320",
                port=5320,
                db_kind="firebird_file",
                db_path=r"C:\Workflex\database\DF03.GDB",
                aux_dir=None,
                oem=OemProfile(
                    exe_names=("DecFlex320.exe", "DecFlex320_original.exe"),
                    launch_candidates=(
                        r"C:\Workflex\DecFlex320.exe",
                        r"C:\Workflex\DecFlex320_original.exe",
                    ),
                ),
                supports_ro_snapshot=False,
                requires_oem_close_for_write=False,
            ),
            AppStationBinding(
                app_id="AP02",
                service_id="02_gases_multigas",
                name="02. Editor de Gases — NAPRO PC-Multigás",
                port=5055,
                db_kind="paradox_file",
                db_path=r"C:\NAPRO\PC-Multigas\Resultados_IM\Resultado_Ibama_6_v2.DB",
                aux_dir=r"C:\NAPRO\PC-Multigas\Tabelas",
                oem=OemProfile(
                    exe_names=("Multigas.exe", "PCMultigas.exe", "PC-Multigas.exe", "Analise.exe"),
                    launch_candidates=(
                        r"C:\NAPRO\PC-Multigas\Multigas.exe",
                        r"C:\NAPRO\PC-Multigas\PCMultigas.exe",
                        r"C:\NAPRO\PC-Multigas\Analise.exe",
                    ),
                ),
                supports_ro_snapshot=True,
                requires_oem_close_for_write=True,
            ),
        ],
        file_roots=[
            FileRootRule("pc01_ap01_db", "AP01 Banco Workflex", r"C:\Workflex\database", "db_dir", True, "AP01"),
            FileRootRule("pc01_ap02_db", "AP02 Resultados Multigás", r"C:\NAPRO\PC-Multigas\Resultados_IM", "db_dir", True, "AP02"),
            FileRootRule("pc01_ap02_tab", "AP02 Tabelas Multigás", r"C:\NAPRO\PC-Multigas\Tabelas", "db_dir", True, "AP02"),
            FileRootRule("pc01_backups", "Backups Estação PC01", r"C:\CBI_Backups\PC01", "aux_dir", True, None),
        ],
    )

    opal1 = StationConfig(
        station_id="OPAL1",
        name="Computador OPAL1 (Opacidade L1 NA9000T + Snap-on)",
        host="127.0.0.1",
        apps=[
            AppStationBinding(
                app_id="AP03",
                service_id="03_opacidade_l1_napro",
                name="03. Editor Opacidade L1 — NAPRO NA9000T",
                port=5056,
                db_kind="paradox_file",
                db_path=r"C:\NAPRO\NA9000T\Resultados\Resultado_multi.DB",
                aux_dir=r"C:\NAPRO\NA9000T\Tabelas",
                oem=OemProfile(
                    exe_names=("Menu9000.exe", "Relatorios.exe", "NA9000T.exe"),
                    launch_candidates=(
                        r"C:\NAPRO\NA9000T\Menu9000.exe",
                    ),
                ),
                supports_ro_snapshot=True,
                requires_oem_close_for_write=True,
            ),
            AppStationBinding(
                app_id="AP04",
                service_id="04_opacidade_l1_snapon",
                name="04. Editor Opacidade L1 — Snap-on OPAL1",
                port=8501,
                db_kind="firebird_file",
                db_path=r"C:\Snap-on\CSM-5000\Data\CSM_DATA.FDB",
                aux_dir=None,
                oem=OemProfile(
                    exe_names=("CSM5000.exe",),
                    launch_candidates=(
                        r"C:\Snap-on\CSM-5000\CSM5000.exe",
                    ),
                ),
                supports_ro_snapshot=False,
                requires_oem_close_for_write=False,
            ),
        ],
        file_roots=[
            FileRootRule("opal1_ap03_db", "AP03 Resultados NA9000T", r"C:\NAPRO\NA9000T\Resultados", "db_dir", True, "AP03"),
            FileRootRule("opal1_ap03_tab", "AP03 Tabelas NA9000T", r"C:\NAPRO\NA9000T\Tabelas", "db_dir", True, "AP03"),
            FileRootRule("opal1_ap03_csv", "AP03 CSVs NA9000T", r"C:\NAPRO\NA9000T\Resultados_CSV", "aux_dir", True, "AP03"),
            FileRootRule("opal1_ap04_db", "AP04 Banco Snap-on L1", r"C:\Snap-on\CSM-5000\Data", "db_dir", True, "AP04"),
            FileRootRule("opal1_backups", "Backups Estação OPAL1", r"C:\CBI_Backups\OPAL1", "aux_dir", True, None),
        ],
    )

    l1_duo = StationConfig(
        station_id="L1_DUO",
        name="Computador L1 (Frenômetro NAPRO DUO)",
        host="127.0.0.1",
        apps=[
            AppStationBinding(
                app_id="AP06",
                service_id="06_frenometro_l1_duo",
                name="06. Editor Frenômetro L1 — NAPRO DUO",
                port=5050,
                db_kind="duf_dir",
                db_path=r"C:\NAPRO\DUO\Arquivos",
                aux_dir=None,
                oem=OemProfile(
                    exe_names=("Duo.exe", "LinhaDUF.exe"),
                    launch_candidates=(
                        r"C:\NAPRO\DUO\Duo.exe",
                        r"C:\NAPRO\LinhaDUF.exe",
                    ),
                ),
                supports_ro_snapshot=False,
                requires_oem_close_for_write=False,
            ),
        ],
        file_roots=[
            FileRootRule("l1duo_ap06_db", "AP06 Pasta .DUF", r"C:\NAPRO\DUO\Arquivos", "db_dir", True, "AP06"),
            FileRootRule("l1duo_backups", "Backups Estação L1_DUO", r"C:\CBI_Backups\L1_DUO", "aux_dir", True, None),
        ],
    )

    opal2 = StationConfig(
        station_id="OPAL2",
        name="Computador OPAL2 (Opacidade L2 Snap-on)",
        host="127.0.0.1",
        apps=[
            AppStationBinding(
                app_id="AP05",
                service_id="05_opacidade_l2_snapon",
                name="05. Editor Opacidade L2 — Snap-on L2",
                port=8500,
                db_kind="firebird_file",
                db_path=r"C:\Snap-on\CSM-5000\Data\CSM_DATA.FDB",
                aux_dir=None,
                oem=OemProfile(
                    exe_names=("CSM5000.exe",),
                    launch_candidates=(
                        r"C:\Snap-on\CSM-5000\CSM5000.exe",
                    ),
                ),
                supports_ro_snapshot=False,
                requires_oem_close_for_write=False,
            ),
        ],
        file_roots=[
            FileRootRule("opal2_ap05_db", "AP05 Banco Snap-on L2", r"C:\Snap-on\CSM-5000\Data", "db_dir", True, "AP05"),
            FileRootRule("opal2_backups", "Backups Estação OPAL2", r"C:\CBI_Backups\OPAL2", "aux_dir", True, None),
        ],
    )

    l2_netbrake = StationConfig(
        station_id="L2_NETBRAKE",
        name="Computador L2 (Frenômetro MultiSensors NetBrake)",
        host="127.0.0.1",
        apps=[
            AppStationBinding(
                app_id="AP07",
                service_id="07_frenometro_l2_netbrake",
                name="07. Editor Frenômetro L2 — NetBrake",
                port=8088,
                db_kind="netbrake_dir",
                db_path=r"C:\Program Files\NetBrake - 26-09-2024 - 218e",
                aux_dir=None,
                oem=OemProfile(
                    exe_names=("NetBrake.exe", "Netbrake32.exe", "NetBrake2.exe"),
                    launch_candidates=(
                        r"C:\Program Files\NetBrake - 26-09-2024 - 218e\NetBrake.exe",
                        r"C:\Program Files\NetBrake - 26-09-2024 - 218e\Netbrake32.exe",
                    ),
                ),
                supports_ro_snapshot=True,
                requires_oem_close_for_write=True,
            ),
        ],
        file_roots=[
            FileRootRule("l2nb_ap07_db", "AP07 Pasta NetBrake", r"C:\Program Files\NetBrake - 26-09-2024 - 218e", "db_dir", True, "AP07"),
            FileRootRule("l2nb_backups", "Backups Estação L2_NETBRAKE", r"C:\CBI_Backups\L2_NETBRAKE", "aux_dir", True, None),
        ],
    )

    return {
        "PC01": pc01,
        "OPAL1": opal1,
        "L1_DUO": l1_duo,
        "OPAL2": opal2,
        "L2_NETBRAKE": l2_netbrake,
    }


DEFAULT_STATIONS: Dict[str, StationConfig] = _build_default_stations()


def get_monitor_data_dir() -> str:
    """Retorna diretório gravável fora de repositórios git para config e segredos do Monitor/Hub."""
    ov = os.environ.get("CBI_MONITOR_CONFIG_DIR", "").strip()
    if ov:
        os.makedirs(ov, exist_ok=True)
        return os.path.abspath(ov)
    if _IS_WINDOWS:
        base = os.environ.get("PROGRAMDATA") or os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "CBI_Sistema", "monitor")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
        path = os.path.join(base, "cbi_sistema", "monitor")
    os.makedirs(path, exist_ok=True)
    return os.path.abspath(path)


def get_agent_data_dir() -> str:
    """Retorna diretório gravável fora de repositórios git para dados locais do Agente/Auxiliar."""
    ov = os.environ.get("CBI_AGENT_DATA_DIR", "").strip()
    if ov:
        os.makedirs(ov, exist_ok=True)
        return os.path.abspath(ov)
    if _IS_WINDOWS:
        base = os.environ.get("PROGRAMDATA") or os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "CBI_Sistema", "agent")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
        path = os.path.join(base, "cbi_sistema", "agent")
    os.makedirs(path, exist_ok=True)
    return os.path.abspath(path)


def station_to_dict(st: StationConfig) -> Dict[str, Any]:
    raw = asdict(st)
    for app in raw.get("apps", []):
        oem = app.get("oem", {})
        for k in ("exe_names", "launch_candidates", "safe_window_titles", "blocked_window_keywords"):
            if isinstance(oem.get(k), tuple):
                oem[k] = list(oem[k])
    return raw


def station_from_dict(data: Dict[str, Any]) -> StationConfig:
    apps: List[AppStationBinding] = []
    for a in data.get("apps", []):
        od = dict(a.get("oem") or {})
        oem = OemProfile(
            exe_names=tuple(od.get("exe_names") or ()),
            launch_candidates=tuple(od.get("launch_candidates") or ()),
            idle_input_sec=int(od.get("idle_input_sec", 45)),
            idle_file_sec=int(od.get("idle_file_sec", 20)),
            max_cpu_pct=float(od.get("max_cpu_pct", 2.0)),
            max_io_bytes=int(od.get("max_io_bytes", 4096)),
            safe_window_titles=tuple(od.get("safe_window_titles") or ()),
            blocked_window_keywords=tuple(od.get("blocked_window_keywords") or DEFAULT_BLOCKED_WINDOW_KEYWORDS),
        )
        apps.append(
            AppStationBinding(
                app_id=str(a["app_id"]).upper(),
                service_id=str(a["service_id"]),
                name=str(a.get("name") or a["app_id"]),
                port=int(a["port"]),
                db_kind=str(a["db_kind"]),
                db_path=str(a["db_path"]),
                aux_dir=a.get("aux_dir"),
                oem=oem,
                supports_ro_snapshot=bool(a.get("supports_ro_snapshot", False)),
                requires_oem_close_for_write=bool(a.get("requires_oem_close_for_write", False)),
            )
        )
    roots = [
        FileRootRule(
            id=str(r["id"]),
            label=str(r.get("label") or r["id"]),
            path=str(r["path"]),
            kind=str(r.get("kind") or "aux_dir"),
            allow_upload=bool(r.get("allow_upload", True)),
            app_id=r.get("app_id"),
        )
        for r in data.get("file_roots", [])
    ]
    return StationConfig(
        station_id=str(data["station_id"]).upper(),
        name=str(data.get("name") or data["station_id"]),
        host=str(data.get("host") or "127.0.0.1"),
        agent_port=int(data.get("agent_port", AGENT_DEFAULT_PORT)),
        mode=str(data.get("mode") or "LOCAL").upper(),
        enabled=bool(data.get("enabled", True)),
        apps=apps,
        file_roots=roots,
    )


def default_network_config_dict() -> Dict[str, Any]:
    return {
        "version": 1,
        "hub_port": HUB_DEFAULT_PORT,
        "poll_interval_sec": 3,
        "cache_refresh_sec": 60,
        "stations": {st_id: station_to_dict(st) for st_id, st in DEFAULT_STATIONS.items()},
    }


def load_network_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = os.path.abspath(config_path) if config_path else os.path.join(get_monitor_data_dir(), "network_config.json")
    cfg = default_network_config_dict()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                for k in ("hub_port", "poll_interval_sec", "cache_refresh_sec"):
                    if k in loaded:
                        cfg[k] = loaded[k]
                if isinstance(loaded.get("stations"), dict):
                    merged = copy.deepcopy(cfg["stations"])
                    for st_id, st_val in loaded["stations"].items():
                        if isinstance(st_val, dict):
                            if st_id in merged:
                                base_st = merged[st_id]
                                for sk in ("name", "host", "agent_port", "mode", "enabled"):
                                    if sk in st_val:
                                        base_st[sk] = st_val[sk]
                                if isinstance(st_val.get("apps"), list) and st_val["apps"]:
                                    base_st["apps"] = st_val["apps"]
                                if isinstance(st_val.get("file_roots"), list) and st_val["file_roots"]:
                                    base_st["file_roots"] = st_val["file_roots"]
                            else:
                                merged[st_id] = st_val
                    cfg["stations"] = merged
        except Exception:
            pass
    return cfg


def save_network_config(cfg: Dict[str, Any], config_path: Optional[str] = None) -> str:
    path = os.path.abspath(config_path) if config_path else os.path.join(get_monitor_data_dir(), "network_config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path
