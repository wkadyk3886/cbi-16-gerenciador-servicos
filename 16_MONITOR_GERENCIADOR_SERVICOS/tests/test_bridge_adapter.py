# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile
import unittest

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cbi_bridge_http_adapter as adapter


class TestBridgeHttpAdapter(unittest.TestCase):
    def test_canonical_hash_ignores_volatile_index_keys(self):
        r1 = {"id": 10, "PLACA": "ABC-1234", "CO": "0,15", "_index": 10}
        r2 = {"id": 25, "PLACA": "ABC-1234", "CO": "0,15", "_index": 25}
        self.assertEqual(adapter.canonical_record_hash(r1), adapter.canonical_record_hash(r2))

    def test_paradox_index_shift_remaps_when_single_exact_match(self):
        rec_orig = {"record_id": 15, "PLACA": "ABC-1234", "DATA": "04/12/2026", "HORA_INI": "10:00:00", "CO_ML_ESC_1_COMB_1": "0,18"}
        rec_new_other = {"record_id": 15, "PLACA": "XYZ-9999", "DATA": "04/12/2026", "HORA_INI": "11:00:00", "CO_ML_ESC_1_COMB_1": "0,50"}
        rec_shifted = {"record_id": 16, "PLACA": "ABC-1234", "DATA": "04/12/2026", "HORA_INI": "10:00:00", "CO_ML_ESC_1_COMB_1": "0,18"}

        base_hash = adapter.canonical_record_hash(rec_orig)
        bkey = adapter.extract_business_key("AP02", rec_orig)

        res = adapter.resolve_conflict_and_target(
            app_id="AP02",
            method="PUT",
            subpath="/api/records/15",
            base_record_hash=base_hash,
            business_key=bkey,
            fetch_one_fn=lambda path: rec_new_other if path == "/api/records/15" else rec_shifted,
            fetch_list_fn=lambda: [rec_new_other, rec_shifted],
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["remapped"])
        self.assertEqual(res["resolved_subpath"], "/api/records/16")

    def test_paradox_fails_closed_as_conflict_on_zero_or_ambiguous_matches(self):
        rec_orig = {"row_id": 5, "PLACA": "ABC-1234", "DATA_HORA": "04/12/2026", "MEDIA_K": "0,25"}
        base_hash = adapter.canonical_record_hash(rec_orig)
        bkey = adapter.extract_business_key("AP03", rec_orig)

        # 0 matches (modified or deleted on station)
        res_zero = adapter.resolve_conflict_and_target(
            app_id="AP03",
            method="PUT",
            subpath="/api/laudos/5",
            base_record_hash=base_hash,
            business_key=bkey,
            fetch_one_fn=lambda path: {"row_id": 5, "PLACA": "ABC-1234", "DATA_HORA": "04/12/2026", "MEDIA_K": "0,99"},
            fetch_list_fn=lambda: [{"row_id": 5, "PLACA": "ABC-1234", "DATA_HORA": "04/12/2026", "MEDIA_K": "0,99"}],
        )
        self.assertFalse(res_zero["ok"])
        self.assertTrue(res_zero["conflict"])

        # 2 matches (ambiguous duplicate records) -> MUST fail closed!
        dup1 = {"row_id": 6, "PLACA": "ABC-1234", "DATA_HORA": "04/12/2026", "MEDIA_K": "0,25"}
        dup2 = {"row_id": 8, "PLACA": "ABC-1234", "DATA_HORA": "04/12/2026", "MEDIA_K": "0,25"}
        res_dup = adapter.resolve_conflict_and_target(
            app_id="AP03",
            method="PUT",
            subpath="/api/laudos/5",
            base_record_hash=base_hash,
            business_key=bkey,
            fetch_one_fn=lambda path: {"row_id": 5, "PLACA": "OUT-0001"},
            fetch_list_fn=lambda: [dup1, dup2],
        )
        self.assertFalse(res_dup["ok"])
        self.assertTrue(res_dup["conflict"])
        self.assertEqual(res_dup["matches"], 2)

    def test_stable_id_apps_detect_conflict_on_modified_record(self):
        orig = {"CLI_COD": 42, "CLI_PLACA": "ABC1D23", "CLI_MEDIANA": "84,2"}
        cur = {"CLI_COD": 42, "CLI_PLACA": "ABC1D23", "CLI_MEDIANA": "91,0"}
        res_ok = adapter.resolve_conflict_and_target(
            app_id="AP01",
            method="POST",
            subpath="/api/laudo/salvar",
            base_record_hash=adapter.canonical_record_hash(orig),
            business_key={"placa": "ABC1D23"},
            fetch_one_fn=lambda path: orig,
            fetch_list_fn=lambda: [],
            target_id_hint="42",
        )
        self.assertTrue(res_ok["ok"])

        res_conflict = adapter.resolve_conflict_and_target(
            app_id="AP01",
            method="POST",
            subpath="/api/laudo/salvar",
            base_record_hash=adapter.canonical_record_hash(orig),
            business_key={"placa": "ABC1D23"},
            fetch_one_fn=lambda path: cur,
            fetch_list_fn=lambda: [],
            target_id_hint="42",
        )
        self.assertFalse(res_conflict["ok"])
        self.assertTrue(res_conflict["conflict"])

    def test_translate_bridge_laudo_for_all_7_apps(self):
        laudo = {
            "placa": "ABC1D23",
            "numero_certificado": "2026001",
            "marca_modelo": "MERCEDES-BENZ/ATEGO 2426",
            "ano_modelo": "2021/2022",
            "cliente_nome": "TRANSPORTES LTDA",
            "cliente_cnpj": "12.345.678/0001-99",
            "data_emissao": "2026-12-04",
            "rt_nome": "JHONE ALVES",
            "tipos_selecionados": ["OPACIDADE", "RUIDO", "GASES", "FRENOMETRO"],
            "dados_opacidade": {
                "opacidade_leituras": [0.30, 0.28, 0.27, 0.29],
                "aceleracao_leituras": [2350, 2360, 2370, 2355],
                "opacidade_maxima_permitida": 1.43,
                "resultado_valor": 0.28,
                "resultado_status": "APROVADO",
            },
            "dados_ruido": {
                "ruido_max_limite": 92.0,
                "rotacao_ensaio_rpm": 1500,
                "marcha_lenta_rpm": 750,
                "ruido_maximo": 88.5,
                "resultado_status": "APROVADO",
            },
            "dados_gases": {
                "resultado_final": "APROVADO",
                "flex": {"rpm_lenta": 850, "med_co_lenta": 0.12, "med_hc_lenta": 18, "rpm_2500": 2510},
            },
            "dados_freio": {"peso_total_kgf": 12000, "eficiencia_total": 62.5},
        }
        for app_id, expected_path in (
            ("AP01", "/api/laudo/salvar"),
            ("AP02", "/api/records"),
            ("AP03", "/api/laudos"),
            ("AP04", "/api/reports"),
            ("AP05", "/api/reports"),
            ("AP06", "/api/laudos"),
            ("AP07", "/api/laudos"),
        ):
            calls = adapter.translate_bridge_laudo_to_http(app_id, laudo)
            self.assertEqual(len(calls), 1, app_id)
            self.assertEqual(calls[0]["method"], "POST")
            self.assertEqual(calls[0]["subpath"], expected_path)
            if app_id == "AP02":
                self.assertEqual(calls[0]["body"]["db_type"], "otto")
                self.assertEqual(calls[0]["body"]["record"]["PLACA"], "ABC1D23")

    def test_translate_calibration_sync_writes_atomic_json(self):
        with tempfile.TemporaryDirectory() as tmpd:
            snap = {"updated_at": "2026-12-04 12:00:00", "total_equipments": 5, "lista_mestra": []}
            res = adapter.translate_calibration_sync("AP04", snap, tmpd)
            self.assertTrue(res["ok"])
            out_file = os.path.join(tmpd, "cbi_calibracoes_ativas.json")
            self.assertTrue(os.path.isfile(out_file))
            with open(out_file, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.assertEqual(loaded["total_equipments"], 5)


if __name__ == "__main__":
    unittest.main()
