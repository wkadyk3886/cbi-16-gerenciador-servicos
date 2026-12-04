# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cbi_idle_detector as idle_mod
import cbi_network_models as models
import cbi_oem_coordinator as coord_mod


class MockDesktopBridge:
    def __init__(self, close_succeeds=True, reopen_succeeds=True):
        self.close_succeeds = close_succeeds
        self.reopen_succeeds = reopen_succeeds
        self.closed_calls = []
        self.reopen_calls = []
        self.probe_ref = None

    def close_oem(self, pids):
        self.closed_calls.append(list(pids))
        if self.close_succeeds and self.probe_ref is not None:
            self.probe_ref.tree = []
        return {"ok": True}

    def reopen_oem(self, exe_path, cwd=None):
        self.reopen_calls.append((exe_path, cwd))
        if self.reopen_succeeds and self.probe_ref is not None:
            self.probe_ref.tree = [{"pid": 555, "ppid": 1, "name": os.path.basename(exe_path), "exe_path": exe_path}]
        return {"ok": self.reopen_succeeds, "pid": 555 if self.reopen_succeeds else None}


class MutableProbe:
    def __init__(self, tree=None):
        self.tree = list(tree or [])

    def has_active_interactive_session(self):
        return True

    def find_oem_process_tree(self, exe_names):
        return list(self.tree)

    def sample_tree_cpu_io(self, pids, interval_sec=1.0):
        return 0.1, 0


class TestOemCoordinator(unittest.TestCase):
    def test_firebird_autodetection_concurrent_vs_exclusive(self):
        self.assertEqual(
            coord_mod.detect_firebird_mode(
                "DF03.GDB",
                probe_fn=lambda host, port, path: (True, True),
            ),
            coord_mod.FB_MODE_CONCURRENT_3050,
        )
        self.assertEqual(
            coord_mod.detect_firebird_mode(
                "CSM_DATA.FDB",
                probe_fn=lambda host, port, path: (False, False),
            ),
            coord_mod.FB_MODE_EXCLUSIVE_CYCLE,
        )

    def test_duo_writes_atomically_without_closing_oem(self):
        with tempfile.TemporaryDirectory() as tmpd:
            duf_dir = os.path.join(tmpd, "Arquivos")
            os.makedirs(duf_dir, exist_ok=True)
            sample = os.path.join(duf_dir, "teste.duf")
            with open(sample, "wb") as f:
                f.write(b"OLD_DUF")

            probe = MutableProbe(tree=[{"pid": 10, "ppid": 1, "name": "Duo.exe", "exe_path": ""}])
            bridge = MockDesktopBridge()
            bridge.probe_ref = probe
            det = idle_mod.OemIdleDetector(probe=probe, helper_state_provider=lambda: None)

            app_cfg = models.AppStationBinding(
                app_id="AP06",
                service_id="06_frenometro_l1_duo",
                name="DUO",
                port=5050,
                db_kind="duf_dir",
                db_path=duf_dir,
                aux_dir=None,
                oem=models.OemProfile(exe_names=("Duo.exe",), launch_candidates=()),
            )
            coordinator = coord_mod.OemWriteCoordinator(
                app_bindings={"AP06": app_cfg},
                idle_detector=det,
                desktop_bridge=bridge,
                backup_root=os.path.join(tmpd, "backups"),
                snapshot_root=os.path.join(tmpd, "snapshots"),
            )

            def do_write():
                with open(sample, "wb") as f:
                    f.write(b"NEW_DUF")
                return {"ok": True}

            res = coordinator.run_coordinated_write("AP06", do_write)
            self.assertTrue(res["ok"])
            self.assertEqual(bridge.closed_calls, [])
            self.assertEqual(bridge.reopen_calls, [])
            with open(sample, "rb") as f:
                self.assertEqual(f.read(), b"NEW_DUF")

    def test_paradox_rollback_before_reopen_when_validation_fails(self):
        with tempfile.TemporaryDirectory() as tmpd:
            res_dir = os.path.join(tmpd, "Resultados")
            tab_dir = os.path.join(tmpd, "Tabelas")
            os.makedirs(res_dir, exist_ok=True)
            os.makedirs(tab_dir, exist_ok=True)
            db_file = os.path.join(res_dir, "Resultado_multi.DB")
            px_file = os.path.join(res_dir, "Resultado_multi.PX")
            with open(db_file, "wb") as f:
                f.write(b"ORIGINAL_DB_BYTES")
            with open(px_file, "wb") as f:
                f.write(b"ORIGINAL_PX_BYTES")
            old_ts = time.time() - 120
            os.utime(db_file, (old_ts, old_ts))
            os.utime(px_file, (old_ts, old_ts))

            oem_exe = os.path.join(tmpd, "Menu9000.exe")
            with open(oem_exe, "wb") as f:
                f.write(b"MZ")

            events = []
            probe = MutableProbe(tree=[{"pid": 300, "ppid": 1, "name": "Menu9000.exe", "exe_path": oem_exe}])

            class TrackingBridge(MockDesktopBridge):
                def close_oem(self, pids):
                    events.append("close")
                    return super().close_oem(pids)

                def reopen_oem(self, exe_path, cwd=None):
                    with open(db_file, "rb") as _fh:
                        events.append(("reopen", _fh.read()))
                    return super().reopen_oem(exe_path, cwd=cwd)

            bridge = TrackingBridge()
            bridge.probe_ref = probe
            det = idle_mod.OemIdleDetector(
                probe=probe,
                helper_state_provider=lambda: {
                    "timestamp": time.time(),
                    "input_idle_sec": 80,
                    "windows": [{"pid": 300, "title": "Menu", "has_modal_child": False}],
                },
                cpu_sample_interval_sec=0.0,
            )
            app_cfg = models.AppStationBinding(
                app_id="AP03",
                service_id="03_opacidade_l1_napro",
                name="NA9000T",
                port=5056,
                db_kind="paradox_file",
                db_path=db_file,
                aux_dir=tab_dir,
                oem=models.OemProfile(exe_names=("Menu9000.exe",), launch_candidates=(oem_exe,)),
                supports_ro_snapshot=True,
                requires_oem_close_for_write=True,
            )
            coordinator = coord_mod.OemWriteCoordinator(
                app_bindings={"AP03": app_cfg},
                idle_detector=det,
                desktop_bridge=bridge,
                backup_root=os.path.join(tmpd, "backups"),
                snapshot_root=os.path.join(tmpd, "snapshots"),
                close_timeout_sec=1.0,
            )

            def bad_write():
                with open(db_file, "wb") as f:
                    f.write(b"CORRUPTED_WRITE")
                return {"ok": True}

            res = coordinator.run_coordinated_write(
                "AP03",
                bad_write,
                validate_fn=lambda: False,
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("rolled_back"))
            # Critical invariant: DB MUST be restored BEFORE reopen_oem was called!
            self.assertEqual(events[0], "close")
            self.assertEqual(events[1], ("reopen", b"ORIGINAL_DB_BYTES"))
            with open(db_file, "rb") as f:
                self.assertEqual(f.read(), b"ORIGINAL_DB_BYTES")

    def test_wm_close_timeout_aborts_without_force_kill(self):
        with tempfile.TemporaryDirectory() as tmpd:
            db_file = os.path.join(tmpd, "Resultado_multi.DB")
            with open(db_file, "wb") as f:
                f.write(b"ORIG")
            old_ts = time.time() - 120
            os.utime(db_file, (old_ts, old_ts))

            probe = MutableProbe(tree=[{"pid": 301, "ppid": 1, "name": "Menu9000.exe", "exe_path": ""}])
            bridge = MockDesktopBridge(close_succeeds=False)
            bridge.probe_ref = probe
            det = idle_mod.OemIdleDetector(
                probe=probe,
                helper_state_provider=lambda: {
                    "timestamp": time.time(),
                    "input_idle_sec": 80,
                    "windows": [{"pid": 301, "title": "Menu", "has_modal_child": False}],
                },
                cpu_sample_interval_sec=0.0,
            )
            app_cfg = models.AppStationBinding(
                app_id="AP03",
                service_id="03_opacidade_l1_napro",
                name="NA9000T",
                port=5056,
                db_kind="paradox_file",
                db_path=db_file,
                aux_dir=None,
                oem=models.OemProfile(exe_names=("Menu9000.exe",), launch_candidates=()),
                requires_oem_close_for_write=True,
            )
            coordinator = coord_mod.OemWriteCoordinator(
                app_bindings={"AP03": app_cfg},
                idle_detector=det,
                desktop_bridge=bridge,
                backup_root=os.path.join(tmpd, "backups"),
                snapshot_root=os.path.join(tmpd, "snapshots"),
                close_timeout_sec=0.25,
                poll_close_interval_sec=0.05,
            )
            called = []
            res = coordinator.run_coordinated_write("AP03", lambda: called.append(1) or {"ok": True})
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], models.ERR_OEM_CLOSE_TIMEOUT)
            self.assertEqual(called, [])

    def test_backup_rotation_and_paradox_snapshot_refresh(self):
        with tempfile.TemporaryDirectory() as tmpd:
            src_res = os.path.join(tmpd, "Resultados")
            src_tab = os.path.join(tmpd, "Tabelas")
            os.makedirs(src_res)
            os.makedirs(src_tab)
            db = os.path.join(src_res, "Resultado_Ibama_6_v2.DB")
            lck = os.path.join(src_res, "PARADOX.LCK")
            tab = os.path.join(src_tab, "Cliente.db")
            for p, content in ((db, b"DB"), (lck, b"LCK"), (tab, b"CLI")):
                with open(p, "wb") as f:
                    f.write(content)

            snap_root = os.path.join(tmpd, "snaps")
            snap_info = coord_mod.refresh_paradox_snapshot(
                "AP02",
                {"db_dir": src_res, "aux_dir": src_tab},
                snap_root,
            )
            self.assertTrue(snap_info["ok"])
            self.assertTrue(os.path.isfile(os.path.join(snap_info["dirs"]["db_dir"], "Resultado_Ibama_6_v2.DB")))
            self.assertFalse(os.path.exists(os.path.join(snap_info["dirs"]["db_dir"], "PARADOX.LCK")))
            self.assertTrue(os.path.isfile(os.path.join(snap_info["dirs"]["aux_dir"], "Cliente.db")))

            bkp_root = os.path.join(tmpd, "bkps")
            for _ in range(4):
                coord_mod.create_prewrite_backup("AP02", [db, tab], bkp_root, max_keep=2)
                time.sleep(0.01)
            zips = [f for f in os.listdir(os.path.join(bkp_root, "AP02")) if f.endswith(".zip")]
            self.assertEqual(len(zips), 2)

    def test_per_app_lock_allows_ap01_and_ap02_concurrent_execution(self):
        with tempfile.TemporaryDirectory() as tmpd:
            db1 = os.path.join(tmpd, "DF03.GDB")
            db2 = os.path.join(tmpd, "DUO")
            os.makedirs(db2)
            with open(db1, "wb") as f:
                f.write(b"FB")
            probe = MutableProbe(tree=[])
            det = idle_mod.OemIdleDetector(probe=probe, helper_state_provider=lambda: None)
            bridge = MockDesktopBridge()
            ap01 = models.AppStationBinding(
                app_id="AP01", service_id="01_ruido_workflex", name="AP01", port=5320,
                db_kind="firebird_file", db_path=db1, aux_dir=None,
                oem=models.OemProfile(exe_names=("DecFlex320.exe",), launch_candidates=()),
            )
            ap06 = models.AppStationBinding(
                app_id="AP06", service_id="06_frenometro_l1_duo", name="AP06", port=5050,
                db_kind="duf_dir", db_path=db2, aux_dir=None,
                oem=models.OemProfile(exe_names=("Duo.exe",), launch_candidates=()),
            )
            coordinator = coord_mod.OemWriteCoordinator(
                app_bindings={"AP01": ap01, "AP06": ap06},
                idle_detector=det,
                desktop_bridge=bridge,
                backup_root=os.path.join(tmpd, "bkps"),
                snapshot_root=os.path.join(tmpd, "snaps"),
                firebird_probe_fn=lambda h, p, path: (True, True),
            )
            entered_both = threading.Event()
            in_ap01 = threading.Event()

            def w1():
                in_ap01.set()
                entered_both.wait(timeout=1.5)
                return {"ok": True}

            def w6():
                in_ap01.wait(timeout=1.5)
                entered_both.set()
                return {"ok": True}

            results = {}
            t1 = threading.Thread(target=lambda: results.setdefault("AP01", coordinator.run_coordinated_write("AP01", w1)))
            t6 = threading.Thread(target=lambda: results.setdefault("AP06", coordinator.run_coordinated_write("AP06", w6)))
            t1.start()
            t6.start()
            t1.join(timeout=3)
            t6.join(timeout=3)
            self.assertTrue(entered_both.is_set(), "Locks de AP01 e AP06 deveriam ser independentes")
            self.assertTrue(results["AP01"]["ok"])
            self.assertTrue(results["AP06"]["ok"])


if __name__ == "__main__":
    unittest.main()
