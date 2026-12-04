# Guia de Rede e Comissionamento — Keyence LJ-X8000 (LEA/AMARC)

Este guia descreve o passo a passo físico e de rede para colocar o perfilômetro **Keyence LJ-X8000** (cabeçote **LJ-X8060**) na **mesma rede Ethernet do Hanwha HCR-14** (`192.168.1.0/24`) e ativar o MCP em modo real (`tcp`).

---

## 1. Mapa de IPs da Célula de Selagem

| Equipamento | Endereço IP | Máscara | Porta Principal | Observação |
| :--- | :---: | :---: | :---: | :--- |
| **Hanwha HCR-14** | `192.168.1.104` | `255.255.255.0` | `502` (Modbus TCP) | Já em operação |
| **Keyence LJ-X8000** | **`192.168.1.105`** | `255.255.255.0` | **`8500`** (TCP Non-Procedural) | IP recomendado (fábrica costuma vir `192.168.0.10`) |
| **PC de Controle (Antigravity)** | `192.168.1.50` *(ou IP atual do PC na faixa `.1.x`)* | `255.255.255.0` | `502` (HCR-14) / **`2121`** (FTP Keyence) | Um único cabo Ethernet no switch |

---

## 2. Configuração no Controlador Keyence LJ-X8000

Você pode fazer isso direto pelo **monitor/mouse ligados no controlador LJ-X8000** ou pelo software **LJ-X Navigator** (via cabo USB ou Ethernet inicial em `192.168.0.x`):

### 2.1. Ajustar IP da Porta Ethernet
1. Acesse **Menu Global (Global Settings)** → **Comunicação (Communications)** → **Ethernet**.
2. Defina:
   - **IP Address:** `192.168.1.105`
   - **Subnet Mask:** `255.255.255.0`
   - **Default Gateway:** `192.168.1.1` (ou `0.0.0.0` em rede isolada)
3. Salve e reinicie o controlador se solicitado.

### 2.2. Habilitar Protocolo TCP/IP Non-Procedural (Porta 8500)
1. Em **Comunicação → Ethernet → Non-procedural**:
   - **Enable / Ativar:** `ON`
   - **Protocolo:** `TCP`
   - **Port Number:** `8500`
   - **Delimiter (Terminador):** `CR+LF` (`\r\n`)
2. Coloque o controlador em modo **RUN** (em modo Setup alguns comandos como `T1`/`M0` retornam erro `ER,...,03`).

### 2.3. (Opcional — Nuvem 3D Automática) Configurar Envio FTP para o PC
Para que cada varredura 3D caia automaticamente como `.csv` no seu computador (sem precisar de DLL proprietária):
1. Em **Global Settings → Output / FTP Client**:
   - **FTP Server IP:** `<IP_DO_SEU_PC>` (ex.: `192.168.1.50`)
   - **Port:** `2121`
   - **Username:** `keyence`
   - **Password:** `ljx8000`
   - **Passive Mode (PASV):** `ON`
2. No programa de inspeção, marque **Output Height Data / Profile CSV via FTP** ao concluir o lote (*Batch Complete*).

---

## 3. Liberar Porta FTP no Firewall do Windows (1 vez, como Administrador)

Se for usar o envio automático de nuvens 3D via FTP (porta `2121`), rode no PowerShell como **Administrador**:

```powershell
New-NetFirewallRule -DisplayName "Keyence LJ-X8000 FTP Receiver" -Direction Inbound -Protocol TCP -LocalPort 2121 -Action Allow
```

*(Para o controle TCP na porta `8500` não é preciso abrir firewall, pois o PC atua como cliente conectando ao controlador.)*

---

## 4. Validar Conexão no Laboratório

Com o cabo Ethernet do LJ-X8000 plugado no mesmo switch do HCR-14 e seu PC na rede `192.168.1.0/24`:

```powershell
cd "g:\Meu Drive\Projetos Antigravity\IC\keyence-ljx8000-mcp"
C:\Users\Rafael\anaconda3\python.exe test_connection.py --host 192.168.1.105 --port 8500
```

Se aparecer **`SUCESSO! Comunicação Ethernet Non-Procedural com o LJ-X8000 validada`**:
1. Em `config.json`, troque `"mode": "sim"` para `"mode": "tcp"`.
2. Para receber nuvens 3D via FTP + HTTP REST (`:8081`), inicie a ponte:
   ```powershell
   C:\Users\Rafael\anaconda3\python.exe bridge_server.py --config config.json
   ```
3. No registro do MCP no Antigravity, remova `"LJX8000_SIM": "true"` (ou aponte `LJX8000_BRIDGE_URL` para `http://127.0.0.1:8081`).
