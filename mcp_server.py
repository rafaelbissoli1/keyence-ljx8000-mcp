"""Servidor MCP stdio (JSON-RPC 2.0) para o perfilômetro Keyence LJ-X8000 + LJ-X8060.

Suporta dois modos de execução:
1. Standalone embutido (padrão quando `LJX8000_BRIDGE_URL` não está definido):
   instancia diretamente o `LJX8000ControllerService` em modo `--sim` ou `config.json`,
   sem precisar abrir um segundo terminal.
2. Modo Ponte HTTP (`LJX8000_BRIDGE_URL=http://127.0.0.1:8081`):
   encaminha todas as chamadas ao `bridge_server.py` (útil quando o HCR-14 Motion Studio
   ou o receptor FTP contínuo precisam compartilhar a mesma sessão).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from bridge_server import LJX8000ControllerService, load_config

BRIDGE_URL = os.environ.get("LJX8000_BRIDGE_URL", "").rstrip("/")
AUTH_TOKEN = os.environ.get("LJX8000_AUTH_TOKEN", "")
HTTP_TIMEOUT = float(os.environ.get("LJX8000_HTTP_TIMEOUT", "30.0"))
CONFIG_PATH = os.environ.get("LJX8000_CONFIG_PATH", "")
FORCE_SIM = os.environ.get("LJX8000_SIM", "").strip().lower() in {"1", "true", "yes"}

SERVER_INFO = {"name": "keyence-ljx8000", "version": "1.0.0"}

_LOCAL_SERVICE: Optional[LJX8000ControllerService] = None


def _get_local_service() -> LJX8000ControllerService:
    global _LOCAL_SERVICE
    if _LOCAL_SERVICE is None:
        cfg_path = Path(CONFIG_PATH) if CONFIG_PATH else None
        cfg = load_config(cfg_path)
        # No modo standalone via MCP stdio, não abre porta FTP automaticamente a menos que explícito
        cfg["ftp_enabled"] = False
        _LOCAL_SERVICE = LJX8000ControllerService(cfg, force_sim=FORCE_SIM)
    return _LOCAL_SERVICE


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "ljx_get_status",
        "description": "Retorna estado da conexão com o Keyence LJ-X8000, modo ativo (sim/tcp/sdk), programa atual e status do receptor FTP.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ljx_trigger_scan",
        "description": "Dispara uma medição única ('single') ou inicia/encerra varredura em lote ('start_batch' / 'stop_batch') no LJ-X8000.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["single", "start_batch", "stop_batch"],
                    "default": "single",
                },
                "duration_s": {"type": "number", "default": 0.0},
            },
        },
    },
    {
        "name": "ljx_get_metrics",
        "description": "Lê as métricas escalares medidas pelo controlador LJ-X8000 (largura, altura, área de seção do cordão e julgamento OK/NG).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ljx_download_pointcloud",
        "description": (
            "Cria automaticamente a pasta 'DD-MM-AA - Leitura N' em scans/, exporta o CSV e NPY (X,Y,Z em mm), "
            "executa a análise completa (conformidade, largura/altura/área, tendências longitudinais e comparação "
            "com a leitura anterior), gera o gráfico 3D em 300 DPI, o relatório Markdown/JSON e o script Python autônomo."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "default": "pu40_scan"},
                "save_npy": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "ljx_get_parameters",
        "description": "Lê o programa ativo e os parâmetros de aquisição/leitura atuais do perfilômetro (frequência, pitch, exposição, linhas de lote, potência do laser, modo de disparo).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ljx_set_parameters",
        "description": "Valida (dry_run=true) ou altera parâmetros de leitura/programa no LJ-X8000. Escrita real exige dry_run=false e operator_confirmed=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "parameters": {
                    "type": "object",
                    "description": "Mapa de parâmetros a alterar (ex.: program_number, sampling_frequency_hz, trigger_pitch_mm, exposure_us, batch_lines, laser_power_pct, trigger_mode).",
                },
                "dry_run": {"type": "boolean", "default": True},
                "operator_confirmed": {"type": "boolean", "default": False},
            },
            "required": ["parameters"],
        },
    },
    {
        "name": "ljx_send_raw_command",
        "description": "Envia comando ASCII Non-Procedural direto ao LJ-X8000 (ex.: 'PR', 'M0', 'T1'). Comandos de escrita exigem operator_confirmed=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "operator_confirmed": {"type": "boolean", "default": False},
            },
            "required": ["command"],
        },
    },
    {
        "name": "ljx_list_scans",
        "description": "Lista as nuvens de pontos 3D (.csv/.npy) já salvas localmente na pasta scans/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "ljx_start_session",
        "description": "Abre (ou trava) uma sessão contínua única no bridge para consolidar todas as partes/pausas do selante em uma única pasta e CSV.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "default": "selante"},
                "manual_lock": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "ljx_finish_session",
        "description": "Encerra a sessão contínua no bridge e executa a análise completa (Plano Zero, gráfico 3D e relatório) sobre o selante inteiro.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _bridge_request(method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = f"{BRIDGE_URL}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {"ok": False, "error": f"HTTP {exc.code}: {body}"}
    except Exception as exc:
        return {"ok": False, "error": f"Falha ao contatar bridge LJ-X8000 ({url}): {exc}"}


def dispatch_tool(name: str, args: Dict[str, Any], service: Optional[LJX8000ControllerService] = None) -> Dict[str, Any]:
    if BRIDGE_URL and service is None:
        if name == "ljx_get_status":
            return _bridge_request("GET", "/status")
        if name == "ljx_trigger_scan":
            return _bridge_request("POST", "/trigger", {"action": args.get("action", "single"), "duration_s": args.get("duration_s", 0.0)})
        if name == "ljx_get_metrics":
            return _bridge_request("GET", "/metrics")
        if name == "ljx_download_pointcloud":
            return _bridge_request("POST", "/pointcloud", {"label": args.get("label", "pu40_scan"), "save_npy": args.get("save_npy", True)})
        if name == "ljx_get_parameters":
            return _bridge_request("GET", "/parameters")
        if name == "ljx_set_parameters":
            return _bridge_request(
                "POST",
                "/parameters",
                {
                    "parameters": args.get("parameters") or {},
                    "dry_run": args.get("dry_run", True),
                    "operator_confirmed": args.get("operator_confirmed", False),
                },
            )
        if name == "ljx_send_raw_command":
            return _bridge_request(
                "POST",
                "/raw",
                {"command": args.get("command", ""), "operator_confirmed": args.get("operator_confirmed", False)},
            )
        if name == "ljx_list_scans":
            return _bridge_request("GET", "/scans")
        if name == "ljx_start_session":
            return _bridge_request(
                "POST",
                "/session/start",
                {"label": args.get("label", "selante"), "manual_lock": args.get("manual_lock", True)},
            )
        if name == "ljx_finish_session":
            return _bridge_request("POST", "/session/finish", {})
        return {"ok": False, "error": f"Ferramenta MCP desconhecida: {name}"}

    svc = service or _get_local_service()
    if name == "ljx_get_status":
        return svc.get_status()
    if name == "ljx_trigger_scan":
        return svc.trigger_scan(action=str(args.get("action", "single")), duration_s=float(args.get("duration_s", 0.0)))
    if name == "ljx_get_metrics":
        return svc.get_metrics()
    if name == "ljx_download_pointcloud":
        return svc.download_pointcloud(label=str(args.get("label", "pu40_scan")), save_npy=bool(args.get("save_npy", True)))
    if name == "ljx_get_parameters":
        return svc.get_parameters()
    if name == "ljx_set_parameters":
        return svc.set_parameters(
            parameters=args.get("parameters") or {},
            dry_run=bool(args.get("dry_run", True)),
            operator_confirmed=bool(args.get("operator_confirmed", False)),
        )
    if name == "ljx_send_raw_command":
        return svc.send_raw_command(
            command=str(args.get("command", "")),
            operator_confirmed=bool(args.get("operator_confirmed", False)),
        )
    if name == "ljx_list_scans":
        return svc.list_scans(limit=int(args.get("limit", 20)))
    if name == "ljx_start_session":
        return svc.start_session(label=str(args.get("label", "selante")), manual_lock=bool(args.get("manual_lock", True)))
    if name == "ljx_finish_session":
        return svc.finish_session()
    return {"ok": False, "error": f"Ferramenta MCP desconhecida: {name}"}


def handle_rpc(msg: Dict[str, Any], service: Optional[LJX8000ControllerService] = None) -> Optional[Dict[str, Any]]:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        result = dispatch_tool(tool_name, tool_args, service=service)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                "isError": not bool(result.get("ok", False)),
            },
        }
    if msg_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Método não suportado: {method}"},
    }


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: Optional[Dict[str, Any]] = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        else:
            resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
