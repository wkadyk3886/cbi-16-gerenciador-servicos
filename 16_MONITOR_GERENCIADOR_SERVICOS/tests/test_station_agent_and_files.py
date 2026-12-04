# -*- coding: utf-8 -*-
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cbi_idle_detector as idle_mod
import cbi_network_models as models
import cbi_oem_coordinator as coord_mod
import cbi_station_agent as agent_mod
import cbi_station_auth as auth


class DummyBackendHandler(BaseHTTPRequestHandler):
    records = []
    next_id = 1
    fail_next = False

    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path.startswith("/api/laudos"):
            raw = json.dumps({"ok": True, "items": list(self.records)}).encode()
        elif self.path.startswith("/api/cbi-db/status"):
            raw = json.dumps({"connected": True}).encode()
        else:
            raw = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode() or "{}")
        if self.__class__.fail_next:
            self.__class__.fail_next = False
            raw = json.dumps({"ok": False, "error": "boom"}).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        idx = self.__class__.next_id
        self.__class__.next_id += 1
        rec = dict(body)
        rec["row_id"] = idx
        self.__class__.records.append(rec)
        raw = json.dumps({"ok": True, "row_id": idx}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class DummyProbe:
    def __init__(self, tree=None):
        self.tree = list(tree or [])

    def has_active_interactive_session(self):
        return bool(self.tree)

    def find_oem_process_tree(self, exe_names):
        return list(self.tree)

    def sample_tree_cpu_io(self, pids, interval_sec=1.0):
        return 0.1, 0


class DummyDesktopBridge:
    def __init__(self, probe):
        self.probe = probe

    def close_oem(self, pids):
        self.probe.tree = []
        return {"ok": True}

    def reopen_oem(self, exe_path, cwd=None):
        self.probe.tree = [{"pid": 900, "ppid": 1, "name": os.path.basename(exe_path), "exe_path": exe_path}]
        return {"ok": True, "pid": 900}


class TestStationAgentAndFiles(unittest.TestCase):
    def setUp(self):
        DummyBackendHandler.records = []
        DummyBackendHandler.next_id = 1
        DummyBackendHandler.fail_next = False

        self.tmpd_obj = tempfile.TemporaryDirectory()
        self.tmpd = self.tmpd_obj.name
        self.db_dir = os.path.join(self.tmpd, "Resultados")
        self.aux_dir = os.path.join(self.tmpd, "BackupsAux")
        os.makedirs(self.db_dir)
        os.makedirs(self.aux_dir)
        self.db_file = os.path.join(self.db_dir, "Resultado_multi.DB")
        with open(self.db_file, "wb") as fh:
            fh.write(b"INITIAL_PARADOX_DB")
        old_ts = time.time() - 120
        os.utime(self.db_file, (old_ts, old_ts))

        # Dummy local backend server (AP03)
        self.backend_srv = ThreadingHTTPServer(("127.0.0.1", 0), DummyBackendHandler)
        self.backend_port = self.backend_srv.server_address[1]
        threading.Thread(target=self.backend_srv.serve_forever, daemon=True).start()

        self.secret = auth.load_or_create_secret(os.path.join(self.tmpd, "lan_secret.key"))
        self.ipc_token = "ipc-test-token"
        self.probe = DummyProbe(tree=[])
        self.bridge = DummyDesktopBridge(self.probe)
        self.detector = idle_mod.OemIdleDetector(
            probe=self.probe,
            helper_state_provider=lambda: self.agent.get_desktop_telemetry(),
            cpu_sample_interval_sec=0.0,
        )

        self.station_cfg = models.StationConfig(
            station_id="OPAL1",
            name="OPAL1 Test",
            host="127.0.0.1",
            agent_port=0,
            mode="REMOTE",
            apps=[
                models.AppStationBinding(
                    app_id="AP03",
                    service_id="03_opacidade_l1_napro",
                    name="NA9000T",
                    port=self.backend_port,
                    db_kind="paradox_file",
                    db_path=self.db_file,
                    aux_dir=None,
                    oem=models.OemProfile(exe_names=("Menu9000.exe",), launch_candidates=()),
                    supports_ro_snapshot=True,
                    requires_oem_close_for_write=True,
                )
            ],
            file_roots=[
                models.FileRootRule("db_root", "DB", self.db_dir, "db_dir", True, "AP03"),
                models.FileRootRule("aux_root", "AUX", self.aux_dir, "aux_dir", True, None),
            ],
        )
        self.agent = agent_mod.StationAgentServer(
            host="127.0.0.1",
            port=0,
            station_config=self.station_cfg,
            secret=self.secret,
            ipc_token=self.ipc_token,
            data_dir=os.path.join(self.tmpd, "agent_data"),
            idle_detector=self.detector,
            desktop_bridge=self.bridge,
            validate_db_fn=lambda app_id: True,
        )
        self.agent_port = self.agent.server_address[1]
        threading.Thread(target=self.agent.serve_forever, daemon=True).start()

    def tearDown(self):
        self.agent.shutdown()
        self.agent.server_close()
        self.backend_srv.shutdown()
        self.backend_srv.server_close()
        self.tmpd_obj.cleanup()

    def _req(self, method, path_with_query, body_bytes=b"", extra_headers=None):
        sha = auth.compute_sha256_bytes(body_bytes)
        hdrs = auth.sign_request(self.secret, "CENTRAL", method, path_with_query, sha)
        if extra_headers:
            hdrs.update(extra_headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.agent_port, timeout=5)
        conn.request(method, path_with_query, body=body_bytes, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, resp.headers, raw

    def test_hmac_auth_and_idempotency_store_contract(self):
        # Unauthenticated request -> 401
        conn = http.client.HTTPConnection("127.0.0.1", self.agent_port, timeout=3)
        conn.request("GET", "/agent/v1/health")
        r_unauth = conn.getresponse()
        r_unauth.read()
        conn.close()
        self.assertEqual(r_unauth.status, 401)

        # Authenticated health -> 200
        st, _, raw = self._req("GET", "/agent/v1/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw.decode())["ok"])

        # Execute mutation with Idempotency-Key
        payload = json.dumps({"job_type": "HTTP_FORWARD", "method": "POST", "subpath": "/api/laudos", "payload": {"PLACA": "ABC1D23"}}).encode()
        st1, _, r1 = self._req("POST", "/agent/v1/apps/AP03/execute", payload, {"Idempotency-Key": "job:k1"})
        self.assertEqual(st1, 200)
        self.assertEqual(len(DummyBackendHandler.records), 1)

        # Replay same key & same payload -> cached response, NO duplicate record!
        st2, _, r2 = self._req("POST", "/agent/v1/apps/AP03/execute", payload, {"Idempotency-Key": "job:k1"})
        self.assertEqual(st2, 200)
        self.assertEqual(r1, r2)
        self.assertEqual(len(DummyBackendHandler.records), 1)

        # Same key with different payload -> 422 IDEMPOTENCY_PAYLOAD_MISMATCH
        payload2 = json.dumps({"job_type": "HTTP_FORWARD", "method": "POST", "subpath": "/api/laudos", "payload": {"PLACA": "XYZ9999"}}).encode()
        st3, _, r3 = self._req("POST", "/agent/v1/apps/AP03/execute", payload2, {"Idempotency-Key": "job:k1"})
        self.assertEqual(st3, 422)
        self.assertEqual(json.loads(r3.decode())["error"]["code"], models.ERR_IDEMPOTENCY_PAYLOAD_MISMATCH)

        # In-flight claim -> 409 LOCK_BUSY
        store = self.agent.idempotency_store
        state_claim, _ = store.claim("job:inflight", auth.compute_sha256_bytes(b"{}"))
        self.assertEqual(state_claim, "CLAIMED")
        st4, _, r4 = self._req("POST", "/agent/v1/apps/AP03/execute", b"{}", {"Idempotency-Key": "job:inflight"})
        self.assertEqual(st4, 409)
        self.assertEqual(json.loads(r4.decode())["error"]["code"], models.ERR_LOCK_BUSY)

    def test_file_gateway_traversal_and_streaming_upload_with_db_rollback(self):
        # Traversal blocked
        st_trav, _, r_trav = self._req("GET", "/agent/v1/files?root=aux_root&path=../../etc")
        self.assertEqual(st_trav, 403)
        self.assertEqual(json.loads(r_trav.decode())["error"]["code"], models.ERR_PATH_FORBIDDEN)

        # Streaming upload to aux_dir
        up_bytes = b"CERTIFICADO_CALIBRACAO_PDF"
        st_up, _, r_up = self._req(
            "PUT",
            "/agent/v1/files/upload?root=aux_root&path=cert.pdf&overwrite=true",
            up_bytes,
            {"Idempotency-Key": "job:up1"},
        )
        self.assertEqual(st_up, 200, r_up)
        with open(os.path.join(self.aux_dir, "cert.pdf"), "rb") as fh:
            self.assertEqual(fh.read(), up_bytes)

        # Download streaming verifies content
        st_dl, _, r_dl = self._req("GET", "/agent/v1/files/download?root=aux_root&path=cert.pdf")
        self.assertEqual(st_dl, 200)
        self.assertEqual(r_dl, up_bytes)

        # Upload to db_dir when validation fails -> must rollback to INITIAL_PARADOX_DB!
        self.agent.coordinator.validate_override = False
        self.agent.validate_db_fn = lambda app_id: False
        st_db_fail, _, r_db_fail = self._req(
            "PUT",
            "/agent/v1/files/upload?root=db_root&path=Resultado_multi.DB&overwrite=true",
            b"BAD_DB_BYTES",
            {"Idempotency-Key": "job:up2"},
        )
        self.assertGreaterEqual(st_db_fail, 400)
        self.assertTrue(json.loads(r_db_fail.decode()).get("rolled_back"))
        with open(self.db_file, "rb") as fh:
            self.assertEqual(fh.read(), b"INITIAL_PARADOX_DB")

        # Manual backup endpoint
        st_bkp, _, r_bkp = self._req("POST", "/agent/v1/files/backup/AP03", b"{}", {"Idempotency-Key": "job:bkp1"})
        self.assertEqual(st_bkp, 200, r_bkp)
        self.assertTrue(os.path.isfile(json.loads(r_bkp.decode())["backup_zip"]))

    def test_unauthenticated_upload_rejected_before_staging(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.agent_port, timeout=3)
        conn.request("PUT", "/agent/v1/files/upload?root=aux_root&path=evil.bin", body=b"XYZ")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 401)
        agent_data_files = os.listdir(self.agent.data_dir)
        self.assertFalse(any(fn.startswith("upload_") and fn.endswith(".tmp") for fn in agent_data_files))

    def test_oem_force_close_requires_confirm_and_calls_kill_tree(self):
        from unittest import mock

        self.probe.tree = [{"pid": 777, "ppid": 1, "name": "Menu9000.exe", "exe_path": ""}]
        # Missing confirm / reason -> 400
        st_bad, _, _ = self._req("POST", "/agent/v1/apps/AP03/oem/force_close", b'{"confirm": true}')
        self.assertEqual(st_bad, 400)

        with mock.patch.object(agent_mod.svc_core, "_kill_pid_tree", return_value=(True, "killed")) as m_kill:
            body = json.dumps({"confirm": True, "reason": "Software travado após ensaio"}).encode()
            st_ok, _, raw_ok = self._req("POST", "/agent/v1/apps/AP03/oem/force_close", body)
            self.assertEqual(st_ok, 200, raw_ok)
            data = json.loads(raw_ok.decode())
            self.assertTrue(data["forced"])
            self.assertEqual(data["killed_pids"], [777])
            m_kill.assert_called_once_with(777, force=True)


if __name__ == "__main__":
    unittest.main()
