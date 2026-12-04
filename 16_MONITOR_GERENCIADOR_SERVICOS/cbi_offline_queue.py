# -*- coding: utf-8 -*-
"""
cbi_offline_queue.py — Fila Persistente SQLite, Cache de Leitura Offline,
Controle de Pausa por Estação, Resolução de Conflitos e Auditoria.

100% Python 3.11 stdlib.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

JOB_PENDING = "PENDING"
JOB_WAITING_STATION_ONLINE = "WAITING_STATION_ONLINE"
JOB_WAITING_OEM_IDLE = "WAITING_OEM_IDLE"
JOB_DISPATCHING = "DISPATCHING"
JOB_SUCCEEDED = "SUCCEEDED"
JOB_CONFLICT = "CONFLICT"
JOB_FAILED = "FAILED"
JOB_CANCELLED = "CANCELLED"

DISPATCHABLE_STATUSES = (JOB_PENDING, JOB_WAITING_STATION_ONLINE, JOB_WAITING_OEM_IDLE)
ACTIVE_QUEUE_STATUSES = (JOB_PENDING, JOB_WAITING_STATION_ONLINE, JOB_WAITING_OEM_IDLE, JOB_DISPATCHING)


class OfflineQueueStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_jobs (
                    job_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    station_id TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    method TEXT DEFAULT '',
                    subpath TEXT DEFAULT '',
                    payload_json TEXT DEFAULT '{}',
                    upload_spool_path TEXT DEFAULT '',
                    base_record_hash TEXT,
                    business_key_json TEXT DEFAULT '{}',
                    target_id_hint TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    attempts INTEGER DEFAULT 0,
                    override_seq INTEGER DEFAULT 0,
                    last_error_code TEXT DEFAULT '',
                    last_error_msg TEXT DEFAULT '',
                    conflict_json TEXT DEFAULT '{}',
                    response_json TEXT DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_station_app ON queue_jobs (station_id, app_id, status, created_at)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS read_cache (
                    cache_key TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    subpath TEXT NOT NULL,
                    query_str TEXT DEFAULT '',
                    content_type TEXT DEFAULT 'application/json',
                    status_code INTEGER DEFAULT 200,
                    body_blob BLOB NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS station_controls (
                    station_id TEXT PRIMARY KEY,
                    paused INTEGER DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    actor TEXT NOT NULL,
                    station_id TEXT DEFAULT '',
                    app_id TEXT DEFAULT '',
                    action TEXT NOT NULL,
                    status TEXT DEFAULT 'OK',
                    details_json TEXT DEFAULT '{}'
                )
                """
            )
            conn.commit()

    @staticmethod
    def _row_to_job(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        for jcol, out_col in (
            ("payload_json", "payload"),
            ("business_key_json", "business_key"),
            ("conflict_json", "conflict"),
            ("response_json", "response"),
        ):
            try:
                d[out_col] = json.loads(d.get(jcol) or "{}")
            except Exception:
                d[out_col] = {}
        return d

    def enqueue_job(
        self,
        station_id: str,
        app_id: str,
        job_type: str,
        method: str = "",
        subpath: str = "",
        payload: Any = None,
        upload_spool_path: str = "",
        base_record_hash: Optional[str] = None,
        business_key: Optional[Dict[str, str]] = None,
        target_id_hint: str = "",
        status: str = JOB_PENDING,
        actor: str = "hub",
    ) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex
        idem_key = f"job:{job_id}"
        now = time.time()
        payload_str = json.dumps(payload if payload is not None else {}, ensure_ascii=False)
        bkey_str = json.dumps(business_key or {}, ensure_ascii=False)

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO queue_jobs (
                    job_id, idempotency_key, station_id, app_id, job_type,
                    method, subpath, payload_json, upload_spool_path,
                    base_record_hash, business_key_json, target_id_hint,
                    status, attempts, override_seq, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    job_id,
                    idem_key,
                    str(station_id).upper(),
                    str(app_id).upper(),
                    str(job_type).upper(),
                    str(method).upper(),
                    str(subpath),
                    payload_str,
                    str(upload_spool_path or ""),
                    base_record_hash,
                    bkey_str,
                    str(target_id_hint or ""),
                    status,
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM queue_jobs WHERE job_id = ?", (job_id,)).fetchone()
        self.append_audit(actor, station_id, app_id, f"ENQUEUE_{job_type}", status, {"job_id": job_id, "subpath": subpath})
        return self._row_to_job(row) or {}

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM queue_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def set_station_paused(self, station_id: str, paused: bool, actor: str = "user") -> Dict[str, Any]:
        st = str(station_id).upper()
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO station_controls (station_id, paused, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(station_id) DO UPDATE SET paused = excluded.paused, updated_at = excluded.updated_at
                """,
                (st, 1 if paused else 0, now),
            )
            conn.commit()
        self.append_audit(actor, st, "", "PAUSE_STATION" if paused else "RESUME_STATION", "OK", {"paused": paused})
        return {"ok": True, "station_id": st, "paused": bool(paused)}

    def is_station_paused(self, station_id: str) -> bool:
        st = str(station_id).upper()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT paused FROM station_controls WHERE station_id = ?", (st,)).fetchone()
        return bool(row and row["paused"])

    def next_dispatchable_job(self, station_id: str, app_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        st = str(station_id).upper()
        if self.is_station_paused(st):
            return None
        with self._lock, self._connect() as conn:
            # Bloqueia apenas os apps que tenham algum job anterior parado em CONFLICT ou DISPATCHING
            blocked_rows = conn.execute(
                """
                SELECT DISTINCT app_id FROM queue_jobs
                WHERE station_id = ? AND status IN (?, ?)
                """,
                (st, JOB_CONFLICT, JOB_DISPATCHING),
            ).fetchall()
            blocked_apps = {r["app_id"] for r in blocked_rows}

            if app_id:
                aid = str(app_id).upper()
                if aid in blocked_apps:
                    return None
                row = conn.execute(
                    """
                    SELECT * FROM queue_jobs
                    WHERE station_id = ? AND app_id = ? AND status IN (?, ?, ?)
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (st, aid, *DISPATCHABLE_STATUSES),
                ).fetchone()
                return self._row_to_job(row)

            rows = conn.execute(
                """
                SELECT * FROM queue_jobs
                WHERE station_id = ? AND status IN (?, ?, ?)
                ORDER BY created_at ASC
                """,
                (st, *DISPATCHABLE_STATUSES),
            ).fetchall()
            for r in rows:
                if r["app_id"] not in blocked_apps:
                    return self._row_to_job(r)
        return None

    def mark_job_status(
        self,
        job_id: str,
        status: str,
        error_code: str = "",
        error_msg: str = "",
        conflict_obj: Optional[Dict[str, Any]] = None,
        response_obj: Optional[Dict[str, Any]] = None,
        increment_attempts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM queue_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + (1 if increment_attempts else 0)
            conf_str = json.dumps(conflict_obj, ensure_ascii=False) if conflict_obj is not None else row["conflict_json"]
            resp_str = json.dumps(response_obj, ensure_ascii=False) if response_obj is not None else row["response_json"]
            conn.execute(
                """
                UPDATE queue_jobs
                SET status = ?, attempts = ?, last_error_code = ?, last_error_msg = ?,
                    conflict_json = ?, response_json = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (status, attempts, error_code, error_msg, conf_str, resp_str, now, job_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM queue_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(updated)

    def retry_job(self, job_id: str, actor: str = "user") -> Dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            return {"ok": False, "error": "Job não encontrado."}
        if job["status"] in (JOB_SUCCEEDED, JOB_CANCELLED):
            return {"ok": False, "error": f"Job já encerrado ({job['status']})."}
        updated = self.mark_job_status(job_id, JOB_PENDING, error_code="", error_msg="")
        self.append_audit(actor, job["station_id"], job["app_id"], "RETRY_JOB", "OK", {"job_id": job_id})
        return {"ok": True, "job": updated}

    def cancel_job(self, job_id: str, actor: str = "user") -> Dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            return {"ok": False, "error": "Job não encontrado."}
        if job["status"] == JOB_SUCCEEDED:
            return {"ok": False, "error": "Job já concluído não pode ser cancelado."}
        updated = self.mark_job_status(job_id, JOB_CANCELLED)
        self.append_audit(actor, job["station_id"], job["app_id"], "CANCEL_JOB", "OK", {"job_id": job_id})
        return {"ok": True, "job": updated}

    def resolve_conflict(self, job_id: str, resolution: str, actor: str = "user") -> Dict[str, Any]:
        res_mode = str(resolution or "").strip().lower()
        if res_mode not in ("apply_mine", "keep_station"):
            return {"ok": False, "error": "Resolução deve ser 'apply_mine' ou 'keep_station'."}
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM queue_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return {"ok": False, "error": "Job não encontrado."}
            now = time.time()
            if res_mode == "keep_station":
                conn.execute(
                    "UPDATE queue_jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                    (JOB_CANCELLED, now, job_id),
                )
                conn.commit()
                self.append_audit(actor, row["station_id"], row["app_id"], "CONFLICT_KEEP_STATION", "OK", {"job_id": job_id})
                return {"ok": True, "job": self.get_job(job_id)}

            # apply_mine: limpa base_record_hash e gera nova idempotency_key para aplicar força controlada
            seq = int(row["override_seq"] or 0) + 1
            new_idem = f"job:{job_id}:override:{seq}"
            conn.execute(
                """
                UPDATE queue_jobs
                SET base_record_hash = NULL,
                    idempotency_key = ?,
                    override_seq = ?,
                    status = ?,
                    last_error_code = '',
                    last_error_msg = '',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (new_idem, seq, JOB_PENDING, now, job_id),
            )
            conn.commit()
        self.append_audit(actor, row["station_id"], row["app_id"], "CONFLICT_APPLY_MINE", "OK", {"job_id": job_id, "override_seq": seq})
        return {"ok": True, "job": self.get_job(job_id)}

    def count_pending_by_station(self) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT station_id, status, COUNT(*) AS cnt
                FROM queue_jobs
                GROUP BY station_id, status
                """
            ).fetchall()
        for r in rows:
            st = r["station_id"]
            bucket = out.setdefault(st, {"pending": 0, "conflict": 0, "failed": 0, "succeeded": 0})
            s = r["status"]
            if s in ACTIVE_QUEUE_STATUSES:
                bucket["pending"] += int(r["cnt"])
            elif s == JOB_CONFLICT:
                bucket["conflict"] += int(r["cnt"])
            elif s == JOB_FAILED:
                bucket["failed"] += int(r["cnt"])
            elif s == JOB_SUCCEEDED:
                bucket["succeeded"] += int(r["cnt"])
        return out

    def list_jobs(
        self,
        station_id: Optional[str] = None,
        app_id: Optional[str] = None,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        clauses = []
        params: List[Any] = []
        if station_id:
            clauses.append("station_id = ?")
            params.append(str(station_id).upper())
        if app_id:
            clauses.append("app_id = ?")
            params.append(str(app_id).upper())
        if status:
            clauses.append("status = ?")
            params.append(str(status).upper())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        ps = max(1, min(500, int(page_size)))
        pg = max(1, int(page))
        offset = (pg - 1) * ps

        with self._lock, self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM queue_jobs {where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM queue_jobs {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*params, ps, offset),
            ).fetchall()
        return {
            "ok": True,
            "items": [self._row_to_job(r) for r in rows],
            "pagination": {
                "page": pg,
                "pageSize": ps,
                "totalItems": total,
                "totalPages": max(1, (total + ps - 1) // ps),
            },
        }

    @staticmethod
    def make_cache_key(station_id: str, app_id: str, subpath: str, query_str: str = "") -> str:
        return f"{str(station_id).upper()}:{str(app_id).upper()}:{subpath}?{query_str}"

    def put_cache(
        self,
        station_id: str,
        app_id: str,
        subpath: str,
        query_str: str,
        content_type: str,
        status_code: int,
        body_blob: bytes,
    ) -> None:
        key = self.make_cache_key(station_id, app_id, subpath, query_str)
        sha = hashlib.sha256(body_blob or b"").hexdigest()
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO read_cache (
                    cache_key, station_id, app_id, subpath, query_str,
                    content_type, status_code, body_blob, body_sha256, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    content_type = excluded.content_type,
                    status_code = excluded.status_code,
                    body_blob = excluded.body_blob,
                    body_sha256 = excluded.body_sha256,
                    fetched_at = excluded.fetched_at
                """,
                (key, station_id.upper(), app_id.upper(), subpath, query_str, content_type, int(status_code), body_blob, sha, now),
            )
            conn.commit()

    def get_cache(
        self,
        station_id: str,
        app_id: str,
        subpath: str,
        query_str: str = "",
    ) -> Optional[Dict[str, Any]]:
        key = self.make_cache_key(station_id, app_id, subpath, query_str)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM read_cache WHERE cache_key = ?", (key,)).fetchone()
        if row is None:
            return None
        return dict(row)

    def append_audit(
        self,
        actor: str,
        station_id: str,
        app_id: str,
        action: str,
        status: str = "OK",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (timestamp, actor, station_id, app_id, action, status, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (time.time(), actor, str(station_id or "").upper(), str(app_id or "").upper(), action, status, json.dumps(details or {}, ensure_ascii=False)),
            )
            conn.commit()

    def list_audit(self, page: int = 1, page_size: int = 50) -> Dict[str, Any]:
        ps = max(1, min(500, int(page_size)))
        pg = max(1, int(page))
        offset = (pg - 1) * ps
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?",
                (ps, offset),
            ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.pop("details_json") or "{}")
            except Exception:
                d["details"] = {}
            items.append(d)
        return {
            "ok": True,
            "items": items,
            "pagination": {
                "page": pg,
                "pageSize": ps,
                "totalItems": total,
                "totalPages": max(1, (total + ps - 1) // ps),
            },
        }
