# Keyence LJ-X8000 — MCP Server, FTP Push Bridge & Analisador 3D (LEA/AMARC)

Servidor **MCP (JSON-RPC 2.0)** + ponte HTTP REST (`:8081`) + servidor **FTP Push (`:2121–2130`, `STOR` + `APPE`)** + **Pull FTP (`:21`)** em Python para o perfilômetro laser 3D **Keyence LJ-X8000-3D** (cabeçote **LJ-X8060**), desenvolvido para operar de forma independente ou integrado ao `hanwha-hcr14-mcp-bridge`.

## Recursos Principais (v1.0 — Validada em Bancada Real)

- **Comunicação Dual sem DLL proprietária:**
  - **TCP Non-Procedural (`:8500`):** leitura de status (`VI`, `RM`, `PR`, `TR`), troca de programas no `SD1` (`PW,1,nnn`) e disparo (`T1` / `BS` / `BE`).
  - **FTP Push (`:2121–2130`, `STOR` + `APPE`) & FTP Pull (`:21`):** recebe automaticamente mapas de altura 15-bit (`*_IMG_HEIGHT_*.png`) e perfis `.csv`, além de permitir leitura direta de `/SD2/lj-x3d/savedata` e `/SD2/lj-x3d/result`.
  - **Encaixe modular:** suporta modo offline (`sim`), modo real (`tcp`) e stub preparado para `LJX8_IF.dll` (`sdk`).
- **Sessão Contínua (Selante Completo em 1 Pasta / 1 CSV):**
  - Todos os blocos recebidos durante uma varredura (mesmo com pausas via `ljx_start_session` / `ljx_finish_session`) são concatenados em **Y contínuo** dentro de uma única pasta **`DD-MM-AA - Leitura N`**, gerando um único `.csv` e `.npy` compatíveis com o **HCR-14 Motion Studio**.
- **Análise Automática + Plano Zero:**
  - Ajuste automático de **Plano Zero** pelas bordas do substrato (`fit_zero_plane_2d` / `_fit_zero_plane_3d`), corrigindo inclinações da chapa.
  - Cálculo de **largura**, **altura**, **área transversal**, dispersão (`CV%`), tendência longitudinal e comparação direta com a leitura anterior (`Leitura N-1`).
  - Geração automática de gráfico **300 DPI** (`nuvem_3d_e_perfil.png`), script autônomo (`analisar_leitura.py`) e relatório (`relatorio_leitura.md` + `resumo_analise.json`).

## Ferramentas MCP (`mcp_server.py`)

| Ferramenta | Função | Segurança |
| :--- | :--- | :--- |
| `ljx_get_status` | Estado da conexão, modo (`sim`/`tcp`/`sdk`), modo `RUN`/`SETUP`, programa ativo e FTP | Somente leitura |
| `ljx_trigger_scan` | Disparo único (`single`) ou lote (`start_batch` / `stop_batch`) | Auditado em JSONL |
| `ljx_get_metrics` | Leitura de métricas (`M0` ou último CSV de resultado no SD2) | Somente leitura |
| `ljx_download_pointcloud` | Puxa nuvem/perfil mais recente e gera pasta `DD-MM-AA - Leitura N` + análise | Auditado |
| `ljx_start_session` | Abre/trava sessão contínua única para consolidar blocos em 1 CSV | Sessão local |
| `ljx_finish_session` | Consolida a sessão contínua e executa análise completa do selante inteiro | Auditado |
| `ljx_get_parameters` | Lê programa ativo e parâmetros configurados | Somente leitura |
| `ljx_set_parameters` | Valida (`dry_run=true`) ou altera parâmetros/programa | `dry_run=true` padrão; escrita exige `operator_confirmed=true` |
| `ljx_send_raw_command` | Envia comando ASCII Non-Procedural direto ao controlador | Escrita exige `operator_confirmed=true` |
| `ljx_list_scans` | Lista as leituras já consolidadas em `scans/` | Somente leitura |

## Início Rápido

```powershell
# 1. Copie o template de configuração e ajuste o IP se necessário
copy config.example.json config.json

# 2. Rode a suíte de testes automatizados (10 testes)
python -m unittest discover -s tests -v

# 3. (1x como Administrador no Windows) Libere portas FTP 2121-2130 e perfil Private
.\setup_lab.ps1 -ConfigureFirewall

# 4. Inicie o receptor FTP Push + ponte HTTP (:8081)
.\setup_lab.ps1 -StartBridge
```

Consulte [`GUIA_REDE_LJX8000.md`](./GUIA_REDE_LJX8000.md) para detalhes de rede e configuração no controlador Keyence.
