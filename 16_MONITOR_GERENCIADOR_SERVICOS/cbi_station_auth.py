# -*- coding: utf-8 -*-
"""
cbi_station_auth.py — Autenticação LAN HMAC-SHA256 com proteção anti-replay
e hash SHA-256 em streaming para uploads grandes (100% Python stdlib).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sys
import time
from typing import Dict, Mapping, Optional, Tuple

import cbi_network_models as models

_IS_WINDOWS = sys.platform.startswith("win")


def default_secret_path(for_agent: bool = False) -> str:
    base_dir = models.get_agent_data_dir() if for_agent else models.get_monitor_data_dir()
    return os.path.join(base_dir, "lan_secret.key")


def load_or_create_secret(secret_path: Optional[str] = None, for_agent: bool = False) -> str:
    """
    Carrega o segredo compartilhado da LAN ou cria um novo de 256 bits (64 hex chars).
    Nunca armazena chaves dentro de repositórios git.
    """
    env_secret = os.environ.get("CBI_LAN_SECRET", "").strip()
    if env_secret:
        return env_secret

    path = os.path.abspath(secret_path) if secret_path else default_secret_path(for_agent=for_agent)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        if val:
            return val

    os.makedirs(os.path.dirname(path), exist_ok=True)
    secret_val = secrets.token_hex(32)
    tmp = f"{path}.{os.getpid()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secret_val + "\n")
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    if not _IS_WINDOWS:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return secret_val


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def compute_sha256_file(path: str, chunk_size: int = 65536) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _canonical_string(method: str, path_with_query: str, timestamp: int, body_sha256: str) -> bytes:
    msg = f"{str(method).upper()}\n{str(path_with_query)}\n{int(timestamp)}\n{str(body_sha256).lower()}"
    return msg.encode("utf-8")


def sign_request(
    secret: str,
    station_id: str,
    method: str,
    path_with_query: str,
    body_sha256: str,
    timestamp: Optional[int] = None,
) -> Dict[str, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    payload = _canonical_string(method, path_with_query, ts, body_sha256)
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return {
        "X-CBI-Station": str(station_id),
        "X-CBI-Timestamp": str(ts),
        "X-CBI-Body-SHA256": str(body_sha256).lower(),
        "X-CBI-Signature": sig,
    }


def _get_header_ci(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v).strip()
    return ""


def verify_request(
    secret: str,
    method: str,
    path_with_query: str,
    headers: Mapping[str, str],
    actual_body_sha256: str,
    now: Optional[int] = None,
    max_skew_sec: int = 60,
) -> Tuple[bool, str, str]:
    """
    Valida autenticação HMAC-SHA256 e proteção anti-replay.
    Retorna: (ok, station_id, error_code)
    """
    station_id = _get_header_ci(headers, "X-CBI-Station")
    ts_raw = _get_header_ci(headers, "X-CBI-Timestamp")
    body_hdr = _get_header_ci(headers, "X-CBI-Body-SHA256").lower()
    sig_hdr = _get_header_ci(headers, "X-CBI-Signature").lower()

    if not station_id or not ts_raw or not body_hdr or not sig_hdr:
        return False, station_id, models.ERR_UNAUTHORIZED

    try:
        ts = int(ts_raw)
    except ValueError:
        return False, station_id, models.ERR_UNAUTHORIZED

    cur_now = int(time.time()) if now is None else int(now)
    if abs(cur_now - ts) > max_skew_sec:
        return False, station_id, models.ERR_UNAUTHORIZED

    if not hmac.compare_digest(body_hdr, str(actual_body_sha256).lower()):
        return False, station_id, models.ERR_INVALID_SIGNATURE

    expected = hmac.new(
        secret.encode("utf-8"),
        _canonical_string(method, path_with_query, ts, body_hdr),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig_hdr, expected):
        return False, station_id, models.ERR_INVALID_SIGNATURE

    return True, station_id, ""
