# -*- coding: utf-8 -*-
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cbi_desktop_helper as helper_mod
import cbi_idle_detector as idle_mod
import cbi_network_models as models


class FakeProbe:
    def __init__(self, interactive=True, tree=None, cpu_pct=0.2, io_bps=128):
        self.interactive = interactive
        self.tree = tree or []
        self.cpu_pct = cpu_pct
        self.io_bps = io_bps

    def has_active_interactive_session(self):
        return self.interactive

    def find_oem_process_tree(self, exe_names):
        return list(self.tree)

    def sample_tree_cpu_io(self, pids, interval_sec=1.0):
        return self.cpu_pct, self.io_bps


class TestIdleDetectorAndDesktopHelper(unittest.TestCase):
    def setUp(self):
        self.profile = models.DEFAULT_STATIONS["PC01"].apps[0].oem

    def test_virtualstore_conflict_detection(self):
        with tempfile.TemporaryDirectory() as tmpd:
            users_root = os.path.join(tmpd, "Users")
            vs_dir = os.path.join(
                users_root,
                "Inspetor",
                "AppData",
                "Local",
                "VirtualStore",
                "Program Files",
                "NetBrake - 26-09-2024 - 218e",
            )
            os.makedirs(vs_dir, exist_ok=True)
            res_clean = idle_mod.check_virtualstore_conflict(
                r"C:\Program Files\NetBrake - 26-09-2024 - 218e", users_root=users_root
            )
            self.assertFalse(res_clean["conflict"])

            with open(os.path.join(vs_dir, "CadVeiculo.DB"), "wb") as fh:
                fh.write(b"fake")
            res_dirty = idle_mod.check_virtualstore_conflict(
                r"C:\Program Files\NetBrake - 26-09-2024 - 218e", users_root=users_root
            )
            self.assertTrue(res_dirty["conflict"])
            self.assertEqual(len(res_dirty["virtualstore_paths"]), 1)

    def test_login_screen_with_no_oem_is_closed_and_safe(self):
        probe = FakeProbe(interactive=False, tree=[])
        det = idle_mod.OemIdleDetector(probe=probe, helper_state_provider=lambda: None)
        res = det.evaluate("AP01", self.profile, [], now=1000.0)
        self.assertEqual(res["state"], models.OEM_CLOSED)
        self.assertTrue(res["safe_to_close"])
        self.assertEqual(res["session_mode"], "LOGIN_SCREEN")

    def test_oem_running_with_missing_or_stale_helper_is_unknown_blocked(self):
        probe = FakeProbe(
            interactive=True,
            tree=[{"pid": 100, "ppid": 1, "name": "DecFlex320.exe", "exe_path": ""}],
        )
        det_missing = idle_mod.OemIdleDetector(probe=probe, helper_state_provider=lambda: None)
        res_m = det_missing.evaluate("AP01", self.profile, [], now=1000.0)
        self.assertEqual(res_m["state"], models.OEM_UNKNOWN_BLOCKED)
        self.assertFalse(res_m["safe_to_close"])

        det_stale = idle_mod.OemIdleDetector(
            probe=probe,
            helper_state_provider=lambda: {"timestamp": 985.0, "input_idle_sec": 120, "windows": []},
        )
        res_s = det_stale.evaluate("AP01", self.profile, [], now=1000.0)
        self.assertEqual(res_s["state"], models.OEM_UNKNOWN_BLOCKED)
        self.assertFalse(res_s["safe_to_close"])

    def test_all_5_layers_and_child_process_blocking(self):
        with tempfile.TemporaryDirectory() as tmpd:
            db_file = os.path.join(tmpd, "DF03.GDB")
            with open(db_file, "wb") as fh:
                fh.write(b"data")
            old_ts = 1000.0 - 120.0
            os.utime(db_file, (old_ts, old_ts))

            tree = [
                {"pid": 100, "ppid": 1, "name": "Menu9000.exe", "exe_path": ""},
                {"pid": 200, "ppid": 100, "name": "EnsaioChild.exe", "exe_path": ""},
            ]

            # Layer 1 fails: recent input
            probe = FakeProbe(interactive=True, tree=tree, cpu_pct=0.5, io_bps=0)
            det1 = idle_mod.OemIdleDetector(
                probe=probe,
                helper_state_provider=lambda: {
                    "timestamp": 999.0,
                    "input_idle_sec": 10,
                    "windows": [{"pid": 100, "title": "Menu Principal", "has_modal_child": False}],
                },
            )
            self.assertEqual(det1.evaluate("AP01", self.profile, [db_file], now=1000.0)["state"], models.OEM_BUSY_USER_INPUT)

            # Layer 2 fails: child PID has blocked title ("Configuração" / "Ensaio")
            det2_cfg = idle_mod.OemIdleDetector(
                probe=probe,
                helper_state_provider=lambda: {
                    "timestamp": 999.0,
                    "input_idle_sec": 60,
                    "windows": [
                        {"pid": 100, "title": "Menu Principal", "has_modal_child": False},
                        {"pid": 200, "title": "Configuração de Porta COM", "has_modal_child": False},
                    ],
                },
            )
            self.assertEqual(det2_cfg.evaluate("AP01", self.profile, [db_file], now=1000.0)["state"], models.OEM_CONFIGURING)

            det2_modal = idle_mod.OemIdleDetector(
                probe=probe,
                helper_state_provider=lambda: {
                    "timestamp": 999.0,
                    "input_idle_sec": 60,
                    "windows": [{"pid": 100, "title": "Workflex", "has_modal_child": True}],
                },
            )
            self.assertEqual(det2_modal.evaluate("AP01", self.profile, [db_file], now=1000.0)["state"], models.OEM_TESTING_ACTIVE)

            # Layer 3 fails: recent DB file write (<20s)
            os.utime(db_file, (995.0, 995.0))
            det3 = idle_mod.OemIdleDetector(
                probe=probe,
                helper_state_provider=lambda: {
                    "timestamp": 999.0,
                    "input_idle_sec": 60,
                    "windows": [{"pid": 100, "title": "Workflex", "has_modal_child": False}],
                },
            )
            self.assertEqual(det3.evaluate("AP01", self.profile, [db_file], now=1000.0)["state"], models.OEM_BUSY_IO)

            # Layer 4 fails: high tree CPU/IO
            os.utime(db_file, (old_ts, old_ts))
            probe_busy = FakeProbe(interactive=True, tree=tree, cpu_pct=5.5, io_bps=8192)
            det4 = idle_mod.OemIdleDetector(
                probe=probe_busy,
                helper_state_provider=lambda: {
                    "timestamp": 999.0,
                    "input_idle_sec": 60,
                    "windows": [{"pid": 100, "title": "Workflex", "has_modal_child": False}],
                },
            )
            self.assertEqual(det4.evaluate("AP01", self.profile, [db_file], now=1000.0)["state"], models.OEM_TESTING_ACTIVE)

            # All 5 layers pass -> IDLE_SAFE
            probe_idle = FakeProbe(interactive=True, tree=tree, cpu_pct=0.4, io_bps=128)
            det_ok = idle_mod.OemIdleDetector(
                probe=probe_idle,
                helper_state_provider=lambda: {
                    "timestamp": 999.0,
                    "input_idle_sec": 60,
                    "windows": [{"pid": 100, "title": "Workflex", "has_modal_child": False}],
                },
            )
            ok_res = det_ok.evaluate("AP01", self.profile, [db_file], now=1000.0)
            self.assertEqual(ok_res["state"], models.OEM_IDLE_SAFE)
            self.assertTrue(ok_res["safe_to_close"])
            self.assertEqual(ok_res["pids"], [100, 200])

    def test_desktop_helper_ipc_server(self):
        with tempfile.TemporaryDirectory() as tmpd:
            token_path = os.path.join(tmpd, "ipc_token.key")
            token = helper_mod.load_or_create_ipc_token(token_path)
            closed_pids = []
            reopened = []

            class DummyDesktopOps:
                def collect_telemetry(self):
                    return {
                        "timestamp": time.time(),
                        "input_idle_sec": 75.0,
                        "username": "inspetor",
                        "windows": [{"pid": 321, "title": "Workflex", "has_modal_child": False}],
                    }

                def send_wm_close(self, pids):
                    closed_pids.extend(pids)
                    return {"ok": True, "signaled_pids": list(pids)}

                def launch_oem(self, exe_path, cwd=None):
                    reopened.append((exe_path, cwd))
                    return {"ok": True, "pid": 999}

            srv = helper_mod.DesktopHelperServer(
                host="127.0.0.1",
                port=0,
                ipc_token=token,
                desktop_ops=DummyDesktopOps(),
            )
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                # Without token -> 401
                conn.request("GET", "/desktop/v1/telemetry")
                r0 = conn.getresponse()
                r0.read()
                self.assertEqual(r0.status, 401)

                # With token -> 200
                conn.request("GET", "/desktop/v1/telemetry", headers={"X-CBI-IPC-Token": token})
                r1 = conn.getresponse()
                d1 = json.loads(r1.read().decode())
                self.assertEqual(r1.status, 200)
                self.assertEqual(d1["username"], "inspetor")

                # Close OEM
                body = json.dumps({"pids": [321]}).encode()
                conn.request(
                    "POST",
                    "/desktop/v1/oem/close",
                    body=body,
                    headers={"X-CBI-IPC-Token": token, "Content-Type": "application/json"},
                )
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 200)
                self.assertEqual(closed_pids, [321])

                # Reopen OEM
                body2 = json.dumps({"exe_path": r"C:\Workflex\DecFlex320.exe"}).encode()
                conn.request(
                    "POST",
                    "/desktop/v1/oem/reopen",
                    body=body2,
                    headers={"X-CBI-IPC-Token": token, "Content-Type": "application/json"},
                )
                r3 = conn.getresponse()
                r3.read()
                self.assertEqual(r3.status, 200)
                self.assertEqual(reopened[0][0], r"C:\Workflex\DecFlex320.exe")
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
