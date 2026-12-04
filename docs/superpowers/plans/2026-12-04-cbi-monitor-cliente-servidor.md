# Plano de Implementação — CBI Monitor Cliente/Servidor & Orquestrador de Estações de Ensaio (V1)

**Spec aprovada:** `docs/superpowers/specs/2026-12-04-cbi-monitor-cliente-servidor-design.md`

---

## Restrições Globais

1. **Núcleo `cbi-16` 100% Python 3.11 stdlib** em `16_MONITOR_GERENCIADOR_SERVICOS/`.
2. **Testável em Linux e funcional em Windows 10/11** com provedores/interfaces injetáveis (`SystemProcessProbe` / `DesktopBridge`).
3. **Fail-Closed rigoroso para software OEM** (`UNKNOWN_BLOCKED` se houver qualquer incerteza; jamais `taskkill /F` automático).
4. **Segurança na LAN** (`HMAC-SHA256`, timestamp ±60 s, `X-CBI-Body-SHA256` em streaming, `Idempotency-Key` atômica).
5. **Formato único de erro:** `{"ok": false, "error": {"code": "<CODE>", "message": "<msg>", "details": {...}}}`.
6. **Retrocompatibilidade total** em modo `LOCAL`.

---

## Tarefas

- [ ] **Task 1 (`cbi-16`):** `cbi_network_models.py`, `cbi_station_auth.py` + `tests/test_station_auth.py`
- [ ] **Task 2 (`cbi-16`):** `cbi_idle_detector.py`, `cbi_desktop_helper.py` + `tests/test_idle_detector.py`
- [ ] **Task 3 (`cbi-16`):** `cbi_oem_coordinator.py` + `tests/test_oem_coordinator.py`
- [ ] **Task 4 (`cbi-16`):** `cbi_bridge_http_adapter.py` + `tests/test_bridge_adapter.py`
- [ ] **Task 5 (`cbi-16`):** `cbi_station_agent.py` + `tests/test_station_agent_and_files.py`
- [ ] **Task 6 (`cbi-16`):** `cbi_offline_queue.py` + `tests/test_offline_queue.py`
- [ ] **Task 7 (`cbi-16`):** `cbi_central_hub.py` + `tests/test_central_hub_proxy.py`
- [ ] **Task 8 (`cbi-16`):** `monitor_servicos_cbi.py`, specs PyInstaller, `INICIAR_AGENTE_ESTACAO.bat`, `INSTALAR_ESTACAO_CBI.bat`, `.github/workflows/build-exe.yml`
- [ ] **Task 9 (`cbi-00`):** `cbi_integration_bridge.py`, `app.py` (ambas cópias), `templates/index.html` (ambas cópias) + `tests/test_bridge_remote_hub.py`
- [ ] **Task 10 (`cbi-01`..`cbi-07`):** `cbi_instance_guard.py`, `cbi_db_manager.py`, `cbi_queue_feedback.js`
- [ ] **Task 11 (`cbi-01`):** Priorizar Firebird `3050`, `GET /api/laudo/<cli_cod>`, `--headless`/`--calc-only`, `202 queued` + `tests/test_ap01_agent_compat.py`
- [ ] **Task 12 (`cbi-02`, `cbi-03`):** CLI `--read-only-snapshot`, `--headless`, `--calc-only`, `202 queued` + testes
- [ ] **Task 13 (`cbi-04`, `cbi-05`, `cbi-06`):** `--headless`, `--calc-only`, `202 queued` + testes
- [ ] **Task 14 (`cbi-07`):** `NetBrake_Web_Editor.spec`, `--read-only-snapshot`, `--headless`, `--calc-only`, `202 queued`, CI `build-exe.yml` + `tests/test_ap07_agent_compat.py`
