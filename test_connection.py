"""Script de diagnóstico de rede para comissionamento do Keyence LJ-X8000 no laboratório.

Uso:
    python test_connection.py --host 192.168.1.105 --port 8500
"""
from __future__ import annotations

import argparse
import socket
import sys

from transport import TcpNonProceduralTransport


def main() -> int:
    parser = argparse.ArgumentParser(description="Testa conectividade Ethernet TCP (porta 8500) com o Keyence LJ-X8000.")
    parser.add_argument("--host", default="192.168.1.105", help="IP do controlador LJ-X8000 (padrão: 192.168.1.105)")
    parser.add_argument("--port", type=int, default=8500, help="Porta TCP Non-Procedural (padrão: 8500)")
    parser.add_argument("--timeout", type=float, default=3.0, help="Timeout em segundos (padrão: 3.0)")
    args = parser.parse_args()

    print(f"[1/3] Testando abertura de socket TCP em {args.host}:{args.port} (timeout={args.timeout}s)...")
    try:
        with socket.create_connection((args.host, args.port), timeout=args.timeout):
            print("  OK: Porta TCP aberta e aceitando conexões.")
    except OSError as exc:
        print(f"  FALHA: Não foi possível conectar em {args.host}:{args.port} -> {exc}")
        print("  Verifique:")
        print("   - Cabo Ethernet conectado ao mesmo switch do HCR-14;")
        print("   - IP do PC na sub-rede 192.168.1.x (ex.: 192.168.1.50 / 255.255.255.0);")
        print("   - IP do LJ-X8000 configurado para 192.168.1.105 e Non-Procedural habilitado na porta 8500.")
        return 1

    tp = TcpNonProceduralTransport(host=args.host, port=args.port, timeout_s=args.timeout)

    print("[2/3] Enviando comando somente-leitura 'PR' (Programa Ativo)...")
    pr = tp.send_raw("PR")
    print(f"  Resposta PR: {pr}")

    print("[3/3] Enviando comando somente-leitura 'M0' (Últimas Métricas Medidas)...")
    m0 = tp.get_metrics()
    print(f"  Resposta M0: {m0}")

    if pr.get("ok"):
        print("\nSUCESSO! Comunicação Ethernet Non-Procedural com o LJ-X8000 validada.")
        print("Próximo passo: altere '\"mode\": \"tcp\"' em config.json e remova LJX8000_SIM=true no MCP.")
        return 0
    print("\nAVISO: Socket TCP abriu, mas o controlador retornou erro no comando 'PR'. Verifique modo Run/Setup no LJ-X8000.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
