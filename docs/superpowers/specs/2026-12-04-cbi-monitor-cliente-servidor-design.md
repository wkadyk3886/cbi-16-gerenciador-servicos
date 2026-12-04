# Design: CBI Monitor Cliente/Servidor & Orquestrador de Estações de Ensaio (V1)

**Data:** 2026-12-04  
**Status:** Pronto para aprovação  
**Repositório principal:** `cbi-16-gerenciador-servicos` (`16_MONITOR_GERENCIADOR_SERVICOS/`)  
**Integrações secundárias:** `cbi-00-central-integrada` + ajustes cirúrgicos em `cbi-01` a `cbi-07`  

---

## 1. Intenção e Motivação

O ecossistema CBI opera sobre **5 computadores de linha de ensaio** equipados com softwares originais de fabricantes (OEM) e bancos de dados locais heterogêneos, enquanto o responsável técnico precisa **monitorar, consultar, editar ensaios (`AP01`–`AP07`), emitir/sincronizar laudos (`AP08`) e acessar/enviar arquivos e pastas centralizadamente a partir do seu computador principal** — inclusive quando uma estação estiver ocupada em ensaio ou temporariamente desligada (offline).

### Topologia Real das 5 Estações

| ID Estação | Nome Operacional | Apps CBI | Família de Processos OEM | Motor de Banco | Caminho Oficial de Produção (na Estação) |
| --- | --- | --- | --- | --- | --- |
| `PC01` | **Computador 01** | `AP01` (Ruído), `AP02` (Gases) | `DecFlex320.exe` (Workflex) + executáveis PC-Multigás (NAPRO) | Firebird 2.5 ODS 11 (`DF03.GDB`) + Paradox 7 BDE (`Resultado_Ibama_6_v2.DB` + `Tabelas`) | `C:\Workflex\database\DF03.GDB` e `C:\NAPRO\PC-Multigas\Resultados_IM\Resultado_Ibama_6_v2.DB` |
| `OPAL1` | **Computador OPAL1** | `AP03` (Opacidade L1 NAPRO), `AP04` (Opacidade L1 Snap-on) | `Menu9000.exe` / `Relatorios.exe` + filhos + `CSM5000.exe` | Paradox 7 BDE + CSV (`Resultado_multi.DB` + `Tabelas`) + Firebird 2.1 ODS 11.1 (`CSM_DATA.FDB`) | `C:\NAPRO\NA9000T\Resultados\Resultado_multi.DB` e `C:\Snap-on\CSM-5000\Data\CSM_DATA.FDB` |
| `L1_DUO` | **Computador L1 (DUO)** | `AP06` (Frenômetro L1) | `Duo.exe` / `LinhaDUF.exe` | Arquivos binários `.DUF` (553.438 B) + índice SQLite | `C:\NAPRO\DUO\Arquivos` |
| `OPAL2` | **Computador OPAL2** | `AP05` (Opacidade L2 Snap-on) | `CSM5000.exe` | Firebird 2.1 ODS 11.1 (`CSM_DATA.FDB`) | `C:\Snap-on\CSM-5000\Data\CSM_DATA.FDB` |
| `L2_NETBRAKE` | **Computador L2 (NetBrake)** | `AP07` (Frenômetro L2) | Executável NetBrake + filhos (MultiSensors) | Paradox 7 conjunto (`CadVeiculo.DB`, `TesteFreio.DB`, `TesteSuspensao.DB`, etc.) | `C:\Program Files\NetBrake - 26-09-2024 - 218e` |

### Por que o modelo atual não atende

Hoje, `cbi_db_manager.py`, `cbi_integration_bridge.py` e `cbi_services_core.py` operam localmente (`127.0.0.1` e caminhos locais `C:\...`). Apenas compartilhar pastas via SMB no Windows gera falhas graves:
1. **Firebird 2.1/2.5 (`AP01`, `AP04`, `AP05`)** rejeita ou corrompe arquivos `.GDB`/`.FDB` abertos via SMB/UNC ou por dois processos `fbserver.exe` concorrentes (inclusive `cbi-01/Workflex/APP/db.py` hoje sobe uma segunda instância na porta `3055` mesmo quando a `3050` do Workflex já está ativa — o que será corrigido).
2. **Paradox 7 / BDE (`AP02`, `AP03`, `AP07`)** mantém travas e cache em memória nos programas OEM (`PARADOX.LCK`, `PDOXUSRS.LCK`, `PDOXUSRS.NET`); gravar via `pypxlib` sobre SMB ou com o OEM ativo corrompe índices (`.PX`, `.XG0`, `.YG0`).
3. O sistema precisa **garantir que nenhum ensaio em andamento ou tela de configuração seja interrompido**, operando tanto com inspetor logado na área de trabalho quanto com o PC parado na tela de login do Windows, e ainda permitir trabalho no PC principal quando uma estação estiver offline.

---

## 2. Objetivos, Não-Objetivos e Anti-Objetivos

### Objetivos (Goals)
1. **Monitoramento em tempo real das 5 estações:** estado de rede (online/offline, latência), disponibilidade e validação não-destrutiva dos 7 bancos, estado da sessão Windows (logado vs. tela de login), estado da árvore completa de processos OEM, saúde dos executáveis editores locais e tamanho/estado da fila.
2. **Implantação 100% `.exe` standalone nas 5 estações:** nenhum dos 5 PCs de ensaio precisa de Python instalado; cada máquina recebe apenas os executáveis compilados via PyInstaller (`AgenteEstacaoCBI.exe`, `AuxiliarDesktopCBI.exe` e os executáveis headless dos editores atribuídos àquela estação).
3. **Edição centralizada transparente no PC principal:** Central Integrada (`cbi-00`), editores `AP01`–`AP07` nas mesmas portas locais (`5320`, `5055`, `5056`, `8501`, `8500`, `5050`, `8088`) e Gerador de Laudos (`AP08`) roteados pelo Hub Central (`cbi-16`).
4. **Múltipla execução coordenada:** fila serializada por `app_id` permitindo coexistência segura entre Software OEM + Editores Web + `AP08` + Monitor, com controles explícitos para **verificar execução, pausar/retomar fila, fechar/reabrir OEM com segurança, reiniciar serviços e resolver conflitos**.
5. **Detecção conservadora de ociosidade OEM (fail-closed) + suporte à tela de login:** arquitetura dual-process na estação (Serviço Windows Session 0 + Auxiliar Gráfico Session 1+) que detecta toda a árvore de processos OEM e só autoriza fechamento com confirmação completa de ociosidade.
6. **Modo offline completo (Opção 1 + Fila/Cache da Opção 2):** com a estação offline ou ocupada, o PC principal continua exibindo o último snapshot em cache, permite usar os **calculadores internos** (`NBR 9714`, `CONAMA`, `rateio`, `randomizer`, conversão de placas) via fallback local no PC principal, enfileira edições nos editores (com aviso nativo `202 queued`) e laudos do `AP08` em SQLite persistente, drenando automaticamente na reconexão com `Idempotency-Key` e detecção de conflito.
7. **Acesso completo a arquivos e pastas (inclui upload seguro na V1):** listagem, download, backup, restauração e upload em streaming dentro de raízes allowlisted, passando obrigatoriamente pela trava de segurança (`CLOSED`/`IDLE_SAFE` + backup + validação + rollback) sempre que o destino for pasta de banco de dados.

### Não-Objetivos (Non-Goals)
- Exposição na internet pública (uso exclusivo em LAN interna da ITL).
- Reescrita completa das interfaces ou regras de negócio dos 7 editores ou do `AP08`.
- Múltiplos PCs centrais gravando simultaneamente (V1 opera com 1 PC Central coordenando as 5 estações).
- Substituição dos softwares OEM durante a coleta física nos sensores da linha.

### Anti-Objetivos (Falhas Inaceitáveis)
- **Interromper um ensaio ou fechar tela de configuração/calibração.** Na menor dúvida (ou se houver sessão interativa com OEM aberto e o Auxiliar Desktop estiver sem resposta), o estado obrigatório é `UNKNOWN_BLOCKED`.
- **Corromper banco Paradox ou Firebird** (jamais subir dois `fbserver.exe` sobre o mesmo `.GDB`/`.FDB`, jamais gravar em Paradox sem fechar OEM e confirmar ausência de `.LCK`, jamais gravar sem backup prévio verificado).
- **Split-brain por UAC `VirtualStore` no `L2_NETBRAKE`:** nunca gravar em `C:\Program Files\NetBrake...` enquanto o OEM escreve silenciosamente em `%LOCALAPPDATA%\VirtualStore\...`.
- **Editar veículo errado por deslocamento de índice Paradox (`AP02`/`AP03`)** ou sobrescrever silenciosamente ensaio recém-feito pelo inspetor.
- **Duplicar laudo/registro** após timeout de rede.
- **Deixar software OEM fechado** após gravação ou reabrir OEM herdando privilégio indevido de Administrador/SYSTEM.
- **Aceitar requisições na LAN sem autenticação HMAC-SHA256.**

---

## 3. Abordagens Consideradas e Decisão Escolhida

1. **Opção 1 — Agente CBI de Estação + Execução Local dos Editores com Proxy no PC Central:** elimina corrupção por SMB e coordena múltiplas execuções no disco da própria estação, mas sozinha não permite trabalhar com estação desligada.
2. **Opção 2 — Espelho Local de Bancos no PC Central com Merge por Delta:** permite trabalho offline, porém exige motor complexo de merge binário/estrutural para 4 formatos legados distintos.
3. **Opção 3 — Pastas Compartilhadas SMB + Agente Semáforo:** simples de prototipar, mas alto risco de corrupção Paradox em rede, exige OEM fechado durante toda edição e depende de permissões SMB/Firewall/UAC em 5 máquinas.

**Escolha definida pelo usuário:** **Opção 1 combinada com a Fila Persistente, Cache de Leitura e Fallback de Calculadores Offline da Opção 2**, com implantação `.exe` standalone nas estações e autorização para pequenos ajustes cirúrgicos em `cbi-01` a `cbi-07`.

---

## 4. Arquitetura Dual-Process nas Estações Windows (Session 0 + Session 1+)

Como as estações precisam atender **tanto quando o inspetor está logado quanto quando o PC está ligado parado na tela de login do Windows**, o agente de cada estação é composto por **dois executáveis leves compilados via PyInstaller (100% Python 3.11 stdlib)**:

```mermaid
flowchart TB
    HUB["PC Principal — CBI Central Hub :8790"] <-->|"LAN HTTP + HMAC-SHA256 + Idempotency-Key"| SVC

    subgraph ESTACAO["Cada PC de Ensaio (Windows 10/11 — Somente .exe Standalone)"]
        subgraph S0["Session 0 — Serviço Windows (sempre ativo desde o boot)"]
            SVC["AgenteEstacaoCBI.exe (:8791)"]
            IDEMP[("agent_idempotency.sqlite")]
            COOR["cbi_oem_coordinator"]
            EDITORS["Backends Web .exe (APxx) + Snapshot RO"]
            SVC <--> IDEMP
            SVC --> COOR
            COOR --> EDITORS
        end

        subgraph S1["Session 1+ — Sessão Interativa do Inspetor (quando logado)"]
            HELPER["AuxiliarDesktopCBI.exe (Tarefa no Logon — mesmo nível do usuário)"]
            OEM["Árvore de Processos OEM (DecFlex / Multigás / NA9000T / CSM5000 / Duo / NetBrake)"]
            HELPER -.->|"GetLastInputInfo, EnumWindows, Tree CPU/IO, WM_CLOSE, Relaunch de-elevado"| OEM
        end

        SVC <-->|"Loopback autenticado 127.0.0.1:8792"| HELPER
    end
```

### Regras de Coordenação entre Session 0 e Session 1+
1. **PC ligado na tela de login (nenhuma sessão `WTSActive` e nenhum processo OEM rodando):**
   - `AgenteEstacaoCBI.exe` (Session 0) detecta via `WTSEnumerateSessions` + enumeração de processos que não há usuário logado nem OEM ativo → estado OEM = **`CLOSED`**.
   - Leituras, gravações, drenagem da fila offline e uploads acontecem normalmente mesmo sem ninguém logado!
2. **Inspetor logado na área de trabalho (sessão `WTSActive` existente):**
   - `AuxiliarDesktopCBI.exe` inicia automaticamente no logon (no contexto do usuário da área de trabalho, **sem elevação desnecessária**), envia telemetria de sessão ao Serviço Session 0 a cada 2 s em `127.0.0.1:8792` (autenticado por token local em `%PROGRAMDATA%\CBI_Sistema\agent\ipc_token.key` com ACL restrita).
   - Quando o Serviço precisa fechar ou reabrir o software OEM: solicita ao `AuxiliarDesktopCBI.exe`, que executa `WM_CLOSE` na janela gráfica e, após a gravação, reabre o OEM **no contexto/privilégio original do usuário** (jamais lança GUI OEM como `SYSTEM` ou Administrador por acidente).
   - **Regra Fail-Closed crítica:** se houver processo OEM em execução **e** o `AuxiliarDesktopCBI.exe` estiver desconectado ou com telemetria mais antiga que 10 s → estado = **`UNKNOWN_BLOCKED`** (bloqueia qualquer fechamento automático!).
3. **Proteção contra UAC `VirtualStore` em `L2_NETBRAKE` (`C:\Program Files\NetBrake - 26-09-2024 - 218e`):**
   - No instalador da estação `L2_NETBRAKE` e em todo boot/health check do Agente, verifica se existem arquivos `.DB`/`.PX` em `%LOCALAPPDATA%\VirtualStore\Program Files\NetBrake - 26-09-2024 - 218e\` (para perfis de usuários em `C:\Users\*`).
   - Se detectar divergência (`VirtualStore` ativo): marca o banco `AP07` como **`VIRTUALSTORE_CONFLICT_BLOCKED`**, bloqueia gravações remotas para evitar split-brain e disponibiliza ação guiada no instalador/Monitor para consolidar os arquivos com backup e liberar ACL de escrita na pasta oficial `C:\Program Files\NetBrake - 26-09-2024 - 218e` (eliminando o redirecionamento UAC de forma definitiva). *(Decisão do arquiteto — revisável).*

---

## 5. Detector de Ociosidade OEM em 5 Camadas (Árvore Completa de Processos)

Antes de fechar qualquer software OEM, o `cbi_idle_detector` (combinando telemetria do `AuxiliarDesktopCBI.exe` + verificações de disco no `AgenteEstacaoCBI.exe`) monitora **toda a família de processos configurados + toda a árvore de processos filhos** (`CreateToolhelp32Snapshot` / `ParentProcessId`) pertencente ao `app_id`. Todos os 5 critérios precisam aprovar para atingir `IDLE_SAFE`:

| Camada | Sinal Monitorado | Critério para `IDLE_SAFE` | Estado quando reprova |
| --- | --- | --- | --- |
| **1. Input do Inspetor** | `GetLastInputInfo` na sessão ativa (`AuxiliarDesktopCBI.exe`) | Inatividade de mouse/teclado ≥ `idle_input_sec` (padrão: **45 s**) | `BUSY_USER_INPUT` |
| **2. Janelas e Modais de toda a árvore OEM** | `EnumWindows` + `GetWindowThreadProcessId` + `GetWindowTextW` + detecção de modais/janelas filhas (`GW_OWNER`) para **todos os PIDs da árvore OEM** | Nenhuma janela contendo termos bloqueados (`"Ensaio"`, `"Medição"`, `"Aceleração"`, `"Calibração"`, `"Configuração"`, `"Config"`, `"Parâmetros"`, `"Teste"`, `"Imprimindo"`, `"Salvando"`, `"Aguarde"`, `"Relatório"`) **e** nenhuma janela modal filha aberta sobre a janela principal | `CONFIGURING` ou `TESTING_ACTIVE` |
| **3. Atividade de Arquivos e Locks** | `mtime` dos arquivos do banco e arquivos `.INI`/`.CSV` da pasta + atividade recente em `PARADOX.LCK`/`PDOXUSRS.LCK` | Nenhuma modificação nos últimos `idle_file_sec` (padrão: **20 s**) | `BUSY_IO` |
| **4. CPU e I/O agregado da árvore OEM** | Soma de `GetProcessTimes` + `GetProcessIoCounters` de **todos os PIDs da árvore OEM** (2 amostras com 1 s de intervalo) | CPU agregada < `max_cpu_pct` (padrão: **2%**) **e** I/O agregado < `max_io_bytes` (padrão: **4 KB/s** — detecta coleta serial COM/sensor) | `TESTING_ACTIVE` |
| **5. Saúde da Telemetria** | Heartbeat do `AuxiliarDesktopCBI.exe` ≤ 10 s (se OEM ativo) e zero erro nos coletores Win32 | Todos os coletores responderam sem erro | `UNKNOWN_BLOCKED` |

### Regra de Encerramento
- O fechamento automático **nunca** usa `taskkill /F` / `TerminateProcess`: apenas `WM_CLOSE` gracioso enviado pela sessão interativa, aguardando até 15 s pela saída completa da árvore de processos e remoção dos arquivos `.LCK`. Se o OEM recusar fechar (por exemplo, caixa *"Deseja salvar alterações?"*), o Agente **aborta a gravação**, devolve o job para `WAITING_OEM_IDLE` e registra alerta no Monitor.
- Encerramento forçado existe apenas via comando manual explícito no Monitor com dupla confirmação (`confirm: true` + `reason` obrigatório registrado em auditoria).

---

## 6. Estratégia por Motor de Banco e Ajustes Cirúrgicos em `cbi-01`–`cbi-07`

### 6.1. Estratégia de Coexistência e Gravação

| Motor / Apps | Leitura Remota | Gravação (Editor, `AP08` ou Upload em pasta de banco) | Backup & Rollback |
| --- | --- | --- | --- |
| **DUO `.DUF` (`AP06`)** | Backend `AP06` local na estação `L1_DUO` (`EditorNaproDUO.exe` headless), sem fechar `Duo.exe`. | Escrita atômica (`.tmp` → `os.replace`) **sem fechar `Duo.exe`** (verifica apenas se o `.DUF` alvo não está travado). | Cópia do `.DUF` alvo (se existente) antes da substituição (retenção: 30 versões). |
| **Firebird (`AP01`, `AP04`, `AP05`) — Autodetecção Automática** | **Modo 1 (Servidor Compartilhado `3050`):** se TCP `127.0.0.1:3050` estiver ativo e conectar sem erro ao `.GDB`/`.FDB` com o OEM aberto → leituras e gravações ocorrem em **modo concorrente sem fechar o OEM**. **Modo 2 (Fallback Lock Exclusivo / Embedded):** se porta `3050` estiver offline ou retornar lock exclusivo/attachment conflict com OEM ativo → aciona automaticamente `CLOSED`/`IDLE_SAFE` → backup frio → fecha OEM → grava → valida → reabre OEM. | Mesma autodetecção no momento da gravação (com trava serializada no Agente para evitar duas gravações simultâneas). | No modo concorrente: cópia/snapshot pré-escrita ou `gbak` quando disponível; no modo fallback: cópia fria do `.GDB`/`.FDB` com OEM fechado (rotação: 30 backups) + restauração automática em caso de falha pós-escrita. |
| **Paradox 7 / BDE (`AP02`, `AP03`, `AP07`)** | **Instância Sombra Read-Only em Snapshot Local:** quando o OEM está aberto, o Agente mantém um snapshot atualizado (cópia somente leitura dos diretórios `Resultados_IM`+`Tabelas` no `AP02`; `Resultados`+`Tabelas`+`Resultados_CSV` no `AP03`; conjunto `.DB`/`.PX`/`.XG*`/`.YG*` no `AP07`) e serve leituras `GET` por uma instância headless `--read-only-snapshot` na estação **sem fechar o software OEM**. | **Protocolo Estrito de Janela Segura:** exige `CLOSED` ou `IDLE_SAFE` → 1) Backup ZIP completo (tabelas + índices + auxiliares) → 2) Se OEM aberto, `WM_CLOSE` gracioso + aguarda saída da árvore OEM e desaparecimento de `PARADOX.LCK`/`PDOXUSRS.LCK` → 3) Garante backend de escrita apontado ao banco de produção real → 4) Executa gravação (e validação de conflito) → 5) Validação estrutural não-destrutiva pós-escrita (rollback automático do ZIP se falhar) → 6) Atualiza snapshot de leitura → 7) Reabre OEM (`was_running=True`) no contexto do usuário. | ZIP completo antes de toda gravação (retenção: últimos 30 por app) + rollback automático antes de reabrir o OEM em caso de erro. |

### 6.2. Ajustes Cirúrgicos Autorizados em `cbi-01` a `cbi-07`

Escopo estritamente mínimo e retrocompatível nos 7 repositórios de editores (mantendo 100% da operação local atual intacta):

1. **`cbi-01` (`AP01` — Workflex):**
   - Corrigir `Workflex/APP/db.py` e `run.py` para **testar e priorizar Firebird Server na porta `3050` antes de qualquer tentativa de iniciar `fbserver.exe` dedicado na `3055`** (só iniciar `3055` quando `3050` estiver comprovadamente offline e o `DecFlex320.exe` não estiver usando o banco) — elimina o risco crítico de dois `fbserver.exe` simultâneos em `DF03.GDB`.
   - Adicionar `GET /api/laudo/<int:cli_cod>` retornando JSON estruturado (necessário para `base_record_hash` e resolução de conflitos sem raspar HTML).
   - Adicionar flag `--headless` / `CBI_AGENT_HEADLESS=1` (e modo `CBI_CALC_ONLY=1`) que não abre navegador nem diálogos modais Tkinter (`TelaAtivacao` / `cbi_db_ui_tk`) na sessão do inspetor; a validação de licença em modo agente retorna erro JSON `403 LICENSE_REQUIRED` em vez de abrir janela travando o servidor, e a estação `PC01` recebe sua `license.lic` assinada normalmente. *(Decisão do arquiteto — revisável).*
2. **`cbi-07` (`AP07` — NetBrake):**
   - Criar novo target PyInstaller **`NetBrake_Web_Editor.spec`** (gerando `NetBrake_Web_Editor.exe` a partir de `NetBrake/app.py`, porta `8088`, sem abrir janela Tkinter/navegador em modo `--headless`) e incluí-lo no workflow `.github/workflows/build-exe.yml` do `cbi-07`.
3. **`cbi-02`, `cbi-03`, `cbi-07` (Paradox — Suporte a Snapshot Read-Only):**
   - Adicionar suporte às flags `--read-only-snapshot --port <p> --db-path <snapshot_path> [--aux-dir <snapshot_aux>] --instance-suffix ro` (repassado ao `cbi_instance_guard.py` como `Local\APxx_RO_SINGLE_INSTANCE` para não colidir com o mutex de escrita e nunca gravar em `APxx_CONFIG.json`), além de `POST /api/cbi-db/reload-snapshot` para recarregar o snapshot sem reiniciar o processo.
4. **Todos os 7 editores (`cbi-01` a `cbi-07`):**
   - Adicionar suporte à variável `CBI_CALC_ONLY=1` (ou inicialização leve sem banco obrigatório para rotas de cálculo puro usadas como fallback offline no PC Central).
   - Adicionar tratamento padronizado no frontend (pequeno módulo compartilhado `cbi_queue_feedback.js` + ajuste no handler de salvar/excluir de cada editor) para reconhecer **`HTTP 202` com `queued: true`**: exibe banner/toast claro *"Salvo na Fila do Monitor (Job #... — aguardando estação online/ociosa)"* sem tentar redirecionar para `/laudo/undefined` nem disparar falso erro ou falso sucesso imediato.

---

## 7. Modo Offline Completo, Fallback de Calculadores e Resolução de Conflitos

### 7.1. Classificação de Rotas no Proxy Reverso Local (`cbi_central_hub.py`)

O Proxy Reverso Local no PC principal escuta nas portas habituais (`5320`, `5055`, `5056`, `8501`, `8500`, `5050`, `8088`) e classifica cada requisição por tabela explícita de rotas de cada `app_id`:

| Classe de Rota | Exemplos | Estação ONLINE + Pronta | Estação OFFLINE ou OEM OCUPADO |
| --- | --- | --- | --- |
| **Leitura (`GET`)** | `/`, `/api/records`, `/api/laudos`, `/api/veiculos`, `/api/stats`, buscas | Encaminha ao Agente (leitura ao vivo ou snapshot Paradox) e atualiza `read_cache` no SQLite local. | Serve do `read_cache` local com cabeçalho `X-CBI-Cache: HIT-OFFLINE` e injeta banner discreto informando data/hora do último snapshot. |
| **Cálculo Stateless (`POST`)** | `/api/nbr9714/gerar`, `/api/nbr9714/calcular`, `/api/calculate`, `/api/assistente-conama`, `/api/converter-placa`, `/api/placa/convert`, `/api/validate`, `/api/randomize`, `/api/rateio`, `/api/conama-limit` | Encaminha ao Agente da estação. | **Nunca enfileira!** Encaminha para o **Fallback Local de Calculadores** rodando no PC Central (`CBI_CALC_ONLY=1` em portas internas loopback gerenciadas pelo Hub), mantendo 100% dos cálculos ativos mesmo com o PC da linha desligado. |
| **Ação Local de Hardware/SO (`POST`)** | `/api/hardware/*`, `/api/cbi-db/browse`, `/api/laudos/open-folder`, `/api/db/browse` | Encaminha apenas se aplicável (ou informa restrição remota). | **Nunca enfileira!** Retorna `503` (`STATION_OFFLINE_LOCAL_ONLY`) com mensagem clara ao usuário. |
| **Mutação de Dados (`POST`/`PUT`/`DELETE`)** | Salvar/editar/excluir/duplicar/restaurar laudos, registros, cabeçalhos, veículos | Envia com `Idempotency-Key` ao Agente; se OEM estiver pronto/concorrente retorna `200`/`201` síncrono; se OEM estiver em ensaio/configuração, enfileira e retorna `202` (`queued: true`). | Persiste em `queue_jobs` (`WAITING_STATION_ONLINE` ou `WAITING_OEM_IDLE`) e retorna **`202 Accepted`** com `job_id` para o banner nativo do editor. |

### 7.2. Execução de `BRIDGE_SYNC_LAUDO` (`AP08`) e `CALIBRATION_SYNC` em Estações `.exe`-only

Como as 5 estações rodam apenas executáveis `.exe` standalone (sem Python nem `pypxlib`/`firebirdsql` dentro do `AgenteEstacaoCBI.exe`), o Agente executa jobs do tipo `BRIDGE_SYNC_LAUDO` e `CALIBRATION_SYNC` por meio de um **Adaptador de Payload → HTTP Local** (`cbi_bridge_http_adapter.py`, 100% stdlib):
- O `cbi_integration_bridge.py` (no PC Central) envia o payload canônico do laudo (`AP08`) ou das calibrações (`AP09`) para `POST /hub/v1/queue/jobs`.
- Quando o Hub despacha esse job ao `AgenteEstacaoCBI.exe` da estação correspondente, o Agente (dentro da janela segura já travada pelo `cbi_oem_coordinator`) traduz o payload canônico em requisições HTTP locais para o executável web `APxx` rodando naquela estação (ex.: `POST /api/laudo/salvar` em `AP01`, `POST /api/records` em `AP02`, `POST /api/laudos` em `AP03`/`AP06`, etc.) — aproveitando toda a validação, cálculos de índices Paradox/Firebird e escrita nativa que já existem dentro dos `.exe` dos editores! *(Decisão do arquiteto — revisável).*

### 7.3. Detecção de Conflitos e Deslocamento de Índice Paradox (`AP02` / `AP03`)

- **Criação de novos registros / `BRIDGE_SYNC_LAUDO`:** gravados com `Idempotency-Key` atômica (`job:<uuid>`), gerando o novo ID/bloco no momento da aplicação — nunca colide nem apaga ensaios recentes do inspetor.
- **Edição/Exclusão de registro existente (`AP01`–`AP07`):**
  - Ao enfileirar, o Hub grava `base_record_hash` (SHA-256 canônico do registro lido no `read_cache` antes da edição) e `business_key` (`{placa, data, hora}` quando disponível).
  - Para **Firebird (`AP01`, `AP04`, `AP05`), `.DUF` (`AP06`) e NetBrake (`AP07` por `Numero`)**: o Agente lê o registro atual pelo ID estável (`GET /api/laudo/<cli_cod>`, etc.) e compara o hash; se divergir → **`CONFLICT`**.
  - Para **Paradox por índice físico (`AP02` `record_id` e `AP03` `row_id`)** — onde a inserção/exclusão de qualquer ensaio na linha desloca os índices dos demais registros:
    1. O Agente lê primeiro o registro no índice original; se o hash bater exatamente com `base_record_hash` → aplica normalmente.
    2. Se o hash no índice original não bater (houve deslocamento), o Agente varre os registros da tabela buscando correspondência **exata** de `base_record_hash` + `business_key`:
       - **Exatamente 1 correspondência exata encontrada:** reescreve o alvo para o novo índice físico dentro da mesma janela travada (OEM fechado, zero chance de novo deslocamento) e aplica com segurança, registrando o remapeamento no log de auditoria.
       - **0 correspondências (registro alterado/excluído na linha) ou >1 correspondências (ambíguo):** **fail-closed → marca `CONFLICT`** com o estado atual e proposto, sem gravar nada, aguardando decisão do operador no Monitor (`Aplicar minha edição` ou `Descartar`). *(Decisão do arquiteto — revisável).*

---

## 8. Contratos de API, Upload em Streaming e Segurança na LAN

### Autenticação e Integridade (LAN)
- Segredo compartilhado `cbi_lan_secret` (256 bits aleatórios) gerado fora de repositórios git em `%PROGRAMDATA%\CBI_Sistema\monitor\lan_secret.key` (com ACL restrita) e provisionado nos 5 PCs pelo assistente/script de instalação.
- Cabeçalhos obrigatórios em todas as chamadas Hub ↔ Agente:
  - `X-CBI-Station`: ID da estação ou `CENTRAL`
  - `X-CBI-Timestamp`: epoch UTC em segundos (janela anti-replay de ±60 s)
  - `X-CBI-Body-SHA256`: hash SHA-256 do corpo calculado em streaming (permite validar uploads grandes em chunks sem carregar o arquivo inteiro em RAM)
  - `X-CBI-Signature`: `HMAC-SHA256(secret, METHOD + "\n" + PATH_WITH_QUERY + "\n" + TIMESTAMP + "\n" + BODY_SHA256)`
  - `Idempotency-Key`: obrigatório em todas as mutações (`job:<uuid>`), validado atomicamente em `agent_idempotency.sqlite` (retenção de 30 dias; payload divergente com mesma chave retorna `422 IDEMPOTENCY_PAYLOAD_MISMATCH`; requisição em voo retorna `409 Conflict`).

### Formato Único de Erro
```json
{
  "ok": false,
  "error": {
    "code": "OEM_BUSY_TESTING",
    "message": "Software OEM DecFlex320.exe em atividade de ensaio; gravação mantida na fila.",
    "details": {
      "station_id": "PC01",
      "app_id": "AP01",
      "oem_state": "TESTING_ACTIVE"
    }
  }
}
```
Códigos padronizados: `UNAUTHORIZED`, `INVALID_SIGNATURE`, `VALIDATION_ERROR`, `STATION_OFFLINE`, `STATION_OFFLINE_LOCAL_ONLY`, `DB_UNAVAILABLE`, `VIRTUALSTORE_CONFLICT_BLOCKED`, `OEM_BUSY_TESTING`, `OEM_BUSY_CONFIGURING`, `OEM_IDLE_UNKNOWN`, `OEM_CLOSE_TIMEOUT`, `LICENSE_REQUIRED`, `LOCK_BUSY`, `CONFLICT`, `IDEMPOTENCY_PAYLOAD_MISMATCH`, `PATH_FORBIDDEN`, `PAYLOAD_TOO_LARGE`, `INTERNAL_ERROR`.

### Endpoints do Agente de Estação (`:8791`)
- `GET /agent/v1/health` — status, hostname, versão, uptime, sessão Windows (`ACTIVE_USER` | `LOGIN_SCREEN`), status do `AuxiliarDesktopCBI.exe`, espaço em disco e status `VirtualStore`.
- `GET /agent/v1/status` — estado dos apps da estação: validação de banco, modo Firebird detectado (`CONCURRENT_3050` | `EXCLUSIVE_CYCLE`), estado OEM + evidências das 5 camadas, PIDs da árvore OEM, saúde do backend `APxx` (escrita e snapshot RO) e trava ativa.
- `POST /agent/v1/apps/{app_id}/service/{action}` — `start | stop | restart` do backend `APxx`.
- `POST /agent/v1/apps/{app_id}/oem/{action}` — `check_idle | close_safe | reopen | force_close` (`force_close` exige `{"confirm": true, "reason": "..."}`).
- `POST /agent/v1/apps/{app_id}/execute` — executa atomicamente mutação (`HTTP_FORWARD` | `BRIDGE_SYNC_LAUDO` | `CALIBRATION_SYNC`) com `Idempotency-Key`, lock serializado, `base_record_hash`, backup pré-escrita e protocolo OEM.
- `GET /agent/v1/apps/{app_id}/proxy/{subpath}` — encaminha leitura (`GET`) ao backend local (ou snapshot RO em Paradox).
- `GET /agent/v1/files?root=<id>&path=<rel>&page=1&pageSize=100` — lista arquivos/pastas nas raízes allowlisted (classificadas como `aux_dir` ou `db_dir`).
- `GET /agent/v1/files/download?root=<id>&path=<rel>` — download em streaming.
- `PUT /agent/v1/files/upload?root=<id>&path=<rel>&overwrite=true` — **upload em streaming (V1)** com verificação incremental de `X-CBI-Body-SHA256` e `Idempotency-Key`. Em `aux_dir`: gravação atômica direta (`.tmp` → `os.replace`). Em `db_dir`: grava em staging temporário e aciona obrigatoriamente o `cbi_oem_coordinator` (`CLOSED`/`IDLE_SAFE` → backup pré-escrita → fecha OEM se necessário → substitui atomicamente → valida integridade estrutural com rollback automático se corrompido → reabre OEM).
- `POST /agent/v1/files/backup/{app_id}` e `POST /agent/v1/files/restore/{app_id}` — cria ou restaura backup nomeado (restauração sempre passa pelo `cbi_oem_coordinator`).

### Endpoints do Monitor Central Hub (`:8790` e espelhados na Central `:8700` sob `/api/monitor-rede/*`)
- `GET /hub/v1/stations` — visão consolidada em tempo real dos 5 PCs, 7 bancos, sessões Windows, estados OEM e contadores da fila.
- `PUT /hub/v1/stations/{station_id}` — configuração de IP/hostname, porta, limiares de ociosidade, família de executáveis OEM e raízes allowlisted.
- `POST /hub/v1/stations/{station_id}/pause` e `/resume` — pausa/retoma drenagem automática da fila da estação.
- `POST /hub/v1/stations/{station_id}/apps/{app_id}/oem/{action}` e `/service/{action}` — controle remoto de OEM e serviços editores.
- `GET /hub/v1/queue?station_id=&app_id=&status=&page=1&pageSize=50` — consulta paginada da fila persistente.
- `POST /hub/v1/queue/jobs` — enfileiramento direto (`AP08` via `cbi_integration_bridge`, calibrações ou upload agendado).
- `POST /hub/v1/queue/jobs/{job_id}/retry` | `/cancel` | `/resolve-conflict` — controle granular e resolução de conflitos (`apply_mine` | `keep_station`).
- `GET /hub/v1/stations/{station_id}/files`, `/download`, `PUT /upload`, `POST /backup/{app_id}`, `POST /restore/{app_id}` — explorador e transferência segura de arquivos (com enfileiramento automático no spool local caso upload para `db_dir` ocorra com a estação offline ou em ensaio).
- `GET /hub/v1/audit?page=1&pageSize=50` — trilha completa de auditoria.

---

## 9. Interface de Operação (Monitor Desktop + Central Web)

O `monitor_servicos_cbi.py` (`cbi-16`) e a aba da Central Integrada (`cbi-00`) passam a oferecer 4 abas integradas:
1. **Estações Remotas (5 PCs):** tabela em tempo real com IP/Latência, Sessão Windows (`Logado` / `Tela Login`), Banco (`OK` / `CACHE` / `VIRTUALSTORE`), Estado OEM com evidência (`OCIOSO 58s`, `EM ENSAIO`, `CONFIGURANDO`, `FECHADO`), contagem da fila e ações diretas (`Abrir Editor`, `Pausar/Retomar Fila`, `Controlar OEM`, `Arquivos/Upload`, `Backup`).
2. **Fila Offline & Pendentes:** todos os jobs enfileirados (edições, `AP08`, calibrações e uploads) com status, tentativas, botão `Reprocessar`, `Cancelar` e `Drenar Agora`.
3. **Conflitos:** comparação lado a lado (estado atual na estação vs. alteração pendente) com ações `Aplicar minha edição` ou `Descartar e manter estação`.
4. **Serviços Locais (00–15):** mantém intacto o monitor/encerrador local atual.

---

## 10. Estrutura de Arquivos e Escopo Completo

### Repositório principal: `cbi-16-gerenciador-servicos/16_MONITOR_GERENCIADOR_SERVICOS/`
- `cbi_network_models.py` — topologia das 5 estações, estados OEM, contratos de erro e config persistente.
- `cbi_station_auth.py` — autenticação HMAC-SHA256 com suporte a streaming SHA-256, anti-replay e gestão de segredos fora do git.
- `cbi_idle_detector.py` — detector em 5 camadas + monitoramento de árvore completa de processos OEM + checagem de `VirtualStore`.
- `cbi_desktop_helper.py` (`AuxiliarDesktopCBI.exe`) — auxiliar leve de Session 1+ para input, janelas, `WM_CLOSE` e reabertura de-elevada de OEMs.
- `cbi_oem_coordinator.py` — lock serializado por `app_id`, autodetecção Firebird `3050`, snapshot Paradox RO, backups com rotação e rollback automático.
- `cbi_bridge_http_adapter.py` — adaptador stdlib que converte `BRIDGE_SYNC_LAUDO` / `CALIBRATION_SYNC` em chamadas HTTP locais para `AP01`–`AP07`.
- `cbi_station_agent.py` (`AgenteEstacaoCBI.exe`) — Serviço Windows Session 0 `:8791`, executor idempotente, gestão de backends e gateway streaming de arquivos/uploads.
- `cbi_offline_queue.py` — SQLite `cbi_network_queue.sqlite` (fila persistente, `read_cache`, spool de uploads, detecção de conflitos e auditoria).
- `cbi_central_hub.py` — servidor `:8790`, poller das 5 estações, dispatcher FIFO, proxy reverso nas portas `5320..8088` e roteamento de calculadores offline (`CBI_CALC_ONLY=1`).
- `monitor_servicos_cbi.py` — evolução da interface Tkinter com abas de Estações, Fila, Conflitos e Explorador/Upload.
- Empacotamento e instalação Windows: `AgenteEstacaoCBI.spec`, `AuxiliarDesktopCBI.spec`, `INSTALAR_ESTACAO_CBI.bat` (instala Serviço Session 0 + Tarefa de logon Session 1+ + regra de Firewall LAN + checagem de `VirtualStore`), atualização do `.github/workflows/build-exe.yml`.
- Suíte de testes automatizados (`tests/test_station_auth.py`, `tests/test_idle_detector.py`, `tests/test_oem_coordinator.py`, `tests/test_offline_queue.py`, `tests/test_central_hub_proxy.py`, `tests/test_file_gateway_upload.py`).

### Integração em `cbi-00-central-integrada/`
- `cbi_integration_bridge.py` — roteamento de `sync_laudo_to_all_editors` e `sync_cbi_calibrations_to_all` para o Hub `:8790` quando o `app_id` estiver configurado como remoto (fallback local preservado).
- `app.py` e `templates/index.html` — rotas `/api/monitor-rede/*` e painel web das 5 estações + fila offline.

### Ajustes cirúrgicos em `cbi-01` a `cbi-07`
- `cbi-01`: priorizar Firebird `3050` antes de `3055`, endpoint `GET /api/laudo/<cli_cod>`, modo `--headless` / `CBI_CALC_ONLY=1` sem modais Tkinter, suporte frontend `202 queued`.
- `cbi-02`, `cbi-03`: modo `--read-only-snapshot` + `--instance-suffix ro`, `CBI_CALC_ONLY=1`, suporte frontend `202 queued`.
- `cbi-04`, `cbi-05`: modo `--headless` / `CBI_CALC_ONLY=1`, suporte frontend `202 queued`.
- `cbi-06`: modo `--headless` / `CBI_CALC_ONLY=1`, suporte frontend `202 queued`.
- `cbi-07`: novo `NetBrake_Web_Editor.spec` (`.exe` web `:8088` + CI build), modo `--read-only-snapshot` + `--instance-suffix ro`, `CBI_CALC_ONLY=1`, suporte frontend `202 queued`.

---

## 11. Decisões Acordadas vs. Decisões do Arquiteto vs. Escopo do Implementador

### Decisões acordadas com o usuário
- Arquitetura **Opção 1 + Fila Persistente / Cache Offline / Calculadores Offline da Opção 2**.
- Implantação **100% `.exe` standalone** nas 5 estações, com ajustes cirúrgicos autorizados em `cbi-01` a `cbi-07`.
- Operação tanto com inspetor logado quanto com PC na tela de login do Windows (dual-process Session 0 + Session 1+).
- Autodetecção automática do modo Firebird (`3050` compartilhado vs. ciclo seguro fecha/grava/reabre).
- Upload de arquivos incluído na V1 passando obrigatoriamente pela trava `CLOSED`/`IDLE_SAFE` + backup + rollback em pastas de banco.

### Decisões técnicas fechadas pelo arquiteto *(favor conferir durante a leitura)*
1. **Conflito e deslocamento de índice Paradox (`AP02`/`AP03`):** o Agente usa `base_record_hash` + chave de negócio (`PLACA`/`DATA`/`HORA`) para remapear o índice físico somente quando existir **1 única correspondência exata**; caso contrário, falha de forma segura em `CONFLICT` para revisão humana.
2. **Execução de `BRIDGE_SYNC_LAUDO` sem Python nas estações:** o `AgenteEstacaoCBI.exe` (stdlib puro) traduz os payloads do `AP08` em chamadas HTTP locais aos executáveis `AP01`–`AP07` já presentes na estação.
3. **Licença HWID em modo headless (`AP01`):** `EditorDecFlex.exe --headless` nunca abre janela modal Tkinter na tela do inspetor; retorna erro estruturado `403 LICENSE_REQUIRED` se a estação `PC01` ainda não tiver `license.lic` provisionada.
4. **Proteção contra UAC `VirtualStore` no `L2_NETBRAKE`:** detecção automática com bloqueio preventivo (`VIRTUALSTORE_CONFLICT_BLOCKED`) e utilitário de consolidação/ACL no instalador da estação antes de liberar escrita remota.
5. **Limiares padrão:** ociosidade de input `45 s`, silêncio de arquivos `20 s`, CPU agregada `< 2%`, I/O `< 4 KB/s`, heartbeat do Hub `3 s`, retenção de `30` backups por app e `30 dias` para chaves `Idempotency-Key` (todos configuráveis).

### Deixado ao implementador
- Organização interna dos índices SQLite, formato das mensagens de log e detalhes visuais finos das novas abas seguindo o tema já existente em `monitor_servicos_cbi.py` e `cbi-00`.
