# -*- coding: utf-8 -*-
import os
import stat
import sys
import tempfile
import time
import unittest

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cbi_network_models as models
import cbi_station_auth as auth


class TestNetworkModelsAndAuth(unittest.TestCase):
    def test_default_stations_cover_all_5_pcs_and_7_apps(self):
        self.assertEqual(
            set(models.DEFAULT_STATIONS.keys()),
            {"PC01", "OPAL1", "L1_DUO", "OPAL2", "L2_NETBRAKE"},
        )
        apps_found = {}
        for st_id, st in models.DEFAULT_STATIONS.items():
            for app in st.apps:
                apps_found[app.app_id] = (st_id, app.port, app.db_kind)
        self.assertEqual(
            set(apps_found.keys()),
            {"AP01", "AP02", "AP03", "AP04", "AP05", "AP06", "AP07"},
        )
        self.assertEqual(apps_found["AP01"][0], "PC01")
        self.assertEqual(apps_found["AP02"][0], "PC01")
        self.assertEqual(apps_found["AP03"][0], "OPAL1")
        self.assertEqual(apps_found["AP04"][0], "OPAL1")
        self.assertEqual(apps_found["AP06"][0], "L1_DUO")
        self.assertEqual(apps_found["AP05"][0], "OPAL2")
        self.assertEqual(apps_found["AP07"][0], "L2_NETBRAKE")

        self.assertEqual(models.HUB_DEFAULT_PORT, 8790)
        self.assertEqual(models.AGENT_DEFAULT_PORT, 8791)
        self.assertEqual(models.DESKTOP_HELPER_DEFAULT_PORT, 8792)

    def test_make_error_contract_and_config_atomic_persistence(self):
        err = models.make_error(
            models.ERR_OEM_BUSY_TESTING,
            "Ensaio ativo no equipamento.",
            {"station_id": "PC01", "app_id": "AP01"},
        )
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "OEM_BUSY_TESTING")
        self.assertEqual(err["error"]["details"]["app_id"], "AP01")

        with tempfile.TemporaryDirectory() as tmpd:
            cfg_path = os.path.join(tmpd, "network_config.json")
            cfg = models.load_network_config(cfg_path)
            self.assertEqual(len(cfg["stations"]), 5)
            cfg["stations"]["PC01"]["host"] = "192.168.10.11"
            cfg["stations"]["PC01"]["mode"] = "REMOTE"
            saved_path = models.save_network_config(cfg, cfg_path)
            self.assertEqual(saved_path, os.path.abspath(cfg_path))
            reloaded = models.load_network_config(cfg_path)
            self.assertEqual(reloaded["stations"]["PC01"]["host"], "192.168.10.11")
            self.assertEqual(reloaded["stations"]["PC01"]["mode"], "REMOTE")

    def test_secret_creation_and_hmac_sign_verify(self):
        with tempfile.TemporaryDirectory() as tmpd:
            sec_path = os.path.join(tmpd, "lan_secret.key")
            sec1 = auth.load_or_create_secret(sec_path)
            sec2 = auth.load_or_create_secret(sec_path)
            self.assertEqual(sec1, sec2)
            self.assertGreaterEqual(len(sec1), 64)
            if not sys.platform.startswith("win"):
                mode = stat.S_IMODE(os.stat(sec_path).st_mode)
                self.assertEqual(mode, 0o600)

            body = b'{"placa":"ABC1D23"}'
            body_file = os.path.join(tmpd, "payload.bin")
            with open(body_file, "wb") as f:
                f.write(body)
            sha_bytes = auth.compute_sha256_bytes(body)
            sha_file = auth.compute_sha256_file(body_file, chunk_size=4)
            self.assertEqual(sha_bytes, sha_file)

            now = int(time.time())
            headers = auth.sign_request(
                sec1,
                "CENTRAL",
                "POST",
                "/agent/v1/apps/AP01/execute?dry=0",
                sha_bytes,
                timestamp=now,
            )
            ok, station, code = auth.verify_request(
                sec1,
                "POST",
                "/agent/v1/apps/AP01/execute?dry=0",
                headers,
                sha_bytes,
                now=now + 10,
            )
            self.assertTrue(ok)
            self.assertEqual(station, "CENTRAL")
            self.assertEqual(code, "")

            # Anti-replay (>60s)
            ok_late, _, code_late = auth.verify_request(
                sec1,
                "POST",
                "/agent/v1/apps/AP01/execute?dry=0",
                headers,
                sha_bytes,
                now=now + 65,
            )
            self.assertFalse(ok_late)
            self.assertEqual(code_late, models.ERR_UNAUTHORIZED)

            # Body adulterado
            bad_sha = auth.compute_sha256_bytes(b'{"placa":"XYZ9999"}')
            ok_tamper, _, code_tamper = auth.verify_request(
                sec1,
                "POST",
                "/agent/v1/apps/AP01/execute?dry=0",
                headers,
                bad_sha,
                now=now,
            )
            self.assertFalse(ok_tamper)
            self.assertEqual(code_tamper, models.ERR_INVALID_SIGNATURE)

            # Segredo errado
            ok_wrong, _, code_wrong = auth.verify_request(
                "0" * 64,
                "POST",
                "/agent/v1/apps/AP01/execute?dry=0",
                headers,
                sha_bytes,
                now=now,
            )
            self.assertFalse(ok_wrong)
            self.assertEqual(code_wrong, models.ERR_INVALID_SIGNATURE)


if __name__ == "__main__":
    unittest.main()
