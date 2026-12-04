# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cbi_offline_queue as q_mod


class TestOfflineQueueStore(unittest.TestCase):
    def test_persistence_fifo_and_conflict_blocks_only_same_app_id(self):
        with tempfile.TemporaryDirectory() as tmpd:
            db_path = os.path.join(tmpd, "cbi_network_queue.sqlite")
            store1 = q_mod.OfflineQueueStore(db_path)

            j1 = store1.enqueue_job(
                station_id="PC01",
                app_id="AP02",
                job_type="HTTP_FORWARD",
                method="PUT",
                subpath="/api/records/5",
                payload={"PLACA": "ABC1D23"},
                base_record_hash="hash1",
                business_key={"placa": "ABC1D23"},
                status=q_mod.JOB_WAITING_STATION_ONLINE,
            )
            j2 = store1.enqueue_job(
                station_id="PC01",
                app_id="AP02",
                job_type="HTTP_FORWARD",
                method="POST",
                subpath="/api/records",
                payload={"PLACA": "DEF5678"},
                status=q_mod.JOB_WAITING_STATION_ONLINE,
            )
            j_ap01 = store1.enqueue_job(
                station_id="PC01",
                app_id="AP01",
                job_type="HTTP_FORWARD",
                method="POST",
                subpath="/api/laudo/salvar",
                payload={"CLI_PLACA": "XYZ9999"},
                status=q_mod.JOB_WAITING_STATION_ONLINE,
            )

            # Reopen DB to verify durability
            store2 = q_mod.OfflineQueueStore(db_path)
            nxt = store2.next_dispatchable_job("PC01")
            self.assertEqual(nxt["job_id"], j1["job_id"])

            # Mark j1 as CONFLICT -> j2 (same AP02) MUST be blocked, while j_ap01 MUST remain dispatchable!
            store2.mark_job_status(j1["job_id"], q_mod.JOB_CONFLICT, conflict_obj={"current": {"PLACA": "OTHER"}})
            nxt_after = store2.next_dispatchable_job("PC01")
            self.assertIsNotNone(nxt_after)
            self.assertEqual(nxt_after["job_id"], j_ap01["job_id"])
            self.assertIsNone(store2.next_dispatchable_job("PC01", app_id="AP02"))

            # Resolve conflict apply_mine -> clears base_record_hash and issues override idempotency key
            res_apply = store2.resolve_conflict(j1["job_id"], "apply_mine", actor="admin")
            self.assertTrue(res_apply["ok"])
            reloaded_j1 = store2.get_job(j1["job_id"])
            self.assertEqual(reloaded_j1["status"], q_mod.JOB_PENDING)
            self.assertIsNone(reloaded_j1["base_record_hash"])
            self.assertIn(":override:", reloaded_j1["idempotency_key"])
            self.assertEqual(store2.next_dispatchable_job("PC01", app_id="AP02")["job_id"], j1["job_id"])

            # Pause station blocks all dispatch
            store2.set_station_paused("PC01", True, actor="admin")
            self.assertTrue(store2.is_station_paused("PC01"))
            self.assertIsNone(store2.next_dispatchable_job("PC01"))
            store2.set_station_paused("PC01", False, actor="admin")
            self.assertIsNotNone(store2.next_dispatchable_job("PC01"))

            # Resolve conflict keep_station cancels job
            store2.mark_job_status(j1["job_id"], q_mod.JOB_CONFLICT, conflict_obj={"x": 1})
            store2.resolve_conflict(j1["job_id"], "keep_station", actor="admin")
            self.assertEqual(store2.get_job(j1["job_id"])["status"], q_mod.JOB_CANCELLED)
            self.assertEqual(store2.next_dispatchable_job("PC01", app_id="AP02")["job_id"], j2["job_id"])

    def test_read_cache_pagination_and_audit(self):
        with tempfile.TemporaryDirectory() as tmpd:
            store = q_mod.OfflineQueueStore(os.path.join(tmpd, "q.sqlite"))
            store.put_cache("OPAL2", "AP05", "/api/reports", "limit=20", "application/json", 200, b'{"items":[1]}')
            hit = store.get_cache("OPAL2", "AP05", "/api/reports", "limit=20")
            self.assertIsNotNone(hit)
            self.assertEqual(hit["body_blob"], b'{"items":[1]}')
            self.assertEqual(hit["content_type"], "application/json")

            for i in range(5):
                store.enqueue_job("OPAL2", "AP05", "HTTP_FORWARD", "POST", "/api/reports", {"i": i})
            pg1 = store.list_jobs(station_id="OPAL2", page=1, page_size=2)
            self.assertEqual(len(pg1["items"]), 2)
            self.assertEqual(pg1["pagination"]["totalItems"], 5)
            self.assertEqual(pg1["pagination"]["totalPages"], 3)

            store.append_audit("user", "OPAL2", "AP05", "OEM_CLOSE", "OK", {"pid": 123})
            aud = store.list_audit(page=1, page_size=10)
            self.assertEqual(len(aud["items"]), 6)
            self.assertEqual(aud["items"][0]["action"], "OEM_CLOSE")


if __name__ == "__main__":
    unittest.main()
