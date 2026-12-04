"""Protocolo Ethernet Non-Procedural (ASCII/TCP) para Keyence LJ-X8000.

Referência geral: Keyence LJ-X8000 Series User's Manual / Communications Manual
(porta TCP padrão 8500, terminador CR+LF).

Este módulo concentra:
- Montagem e validação de comandos ASCII (leitura, disparo, troca de programa e escrita);
- Decodificação de respostas e tabela de códigos de erro;
- Catálogo tipado de parâmetros modificáveis com faixas seguras para o cabeçote LJ-X8060.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

DELIMITER = "\r\n"

# Códigos de erro típicos do protocolo Non-Procedural Keyence série LJ-X / CV-X
KEYENCE_ERROR_CODES: Dict[str, str] = {
    "02": "Comando desconhecido ou inválido para o modo atual.",
    "03": "Comando desabilitado no estado atual (ex.: controlador em modo Setup/Run incompatível).",
    "22": "Parâmetro fora da faixa permitida ou formato incorreto.",
    "24": "Erro de condição de execução (ex.: disparo não permitido durante medição ativa).",
    "31": "Número de programa/SD inválido.",
    "91": "Timeout interno do controlador.",
}

# Comandos somente-leitura considerados seguros para execução direta sem confirmação
READ_ONLY_COMMANDS = frozenset({"PR", "RM", "M0", "MS", "VR", "VI", "TR", "SR", "EXR", "TS", "DR"})


@dataclass(frozen=True)
class ParameterSpec:
    """Especificação de parâmetro ajustável do perfilômetro LJ-X8000 + LJ-X8060."""

    key: str
    description: str
    unit: str
    min_value: float
    max_value: float
    value_type: str  # "int" | "float" | "str"
    ascii_write_prefix: str
    ascii_read_prefix: str
    allowed_values: Optional[Tuple[Any, ...]] = None


# Catálogo de parâmetros comuns para varredura de cordões de PU 40 (LJ-X8060)
PARAMETER_CATALOG: Dict[str, ParameterSpec] = {
    "program_number": ParameterSpec(
        key="program_number",
        description="Número do programa de inspeção ativo no controlador LJ-X8000 (0 a 999).",
        unit="idx",
        min_value=0,
        max_value=999,
        value_type="int",
        ascii_write_prefix="PW,1,",
        ascii_read_prefix="PR",
    ),
    "sampling_frequency_hz": ParameterSpec(
        key="sampling_frequency_hz",
        description="Frequência de amostragem de perfil (Hz) durante a varredura.",
        unit="Hz",
        min_value=10.0,
        max_value=4000.0,
        value_type="float",
        ascii_write_prefix="SW,FREQ,",
        ascii_read_prefix="SR,FREQ",
    ),
    "trigger_pitch_mm": ParameterSpec(
        key="trigger_pitch_mm",
        description="Espaçamento longitudinal (Y) entre linhas de perfil na varredura 3D.",
        unit="mm",
        min_value=0.02,
        max_value=5.0,
        value_type="float",
        ascii_write_prefix="SW,PITCH,",
        ascii_read_prefix="SR,PITCH",
    ),
    "exposure_us": ParameterSpec(
        key="exposure_us",
        description="Tempo de exposição óptica da câmera CMOS do cabeçote LJ-X8060.",
        unit="us",
        min_value=15.0,
        max_value=9600.0,
        value_type="float",
        ascii_write_prefix="SW,EXP,",
        ascii_read_prefix="SR,EXP",
    ),
    "batch_lines": ParameterSpec(
        key="batch_lines",
        description="Quantidade de perfis (linhas Y) capturados por lote 3D.",
        unit="linhas",
        min_value=50,
        max_value=10000,
        value_type="int",
        ascii_write_prefix="SW,BATCH,",
        ascii_read_prefix="SR,BATCH",
    ),
    "laser_power_pct": ParameterSpec(
        key="laser_power_pct",
        description="Potência relativa do laser azul 405 nm (útil para PU 40 escuro/fosco vs. chapa metálica).",
        unit="%",
        min_value=10.0,
        max_value=100.0,
        value_type="float",
        ascii_write_prefix="SW,LPWR,",
        ascii_read_prefix="SR,LPWR",
    ),
    "trigger_mode": ParameterSpec(
        key="trigger_mode",
        description="Modo de disparo da varredura: 'continuous', 'encoder' ou 'external_do'.",
        unit="mode",
        min_value=0,
        max_value=0,
        value_type="str",
        ascii_write_prefix="SW,TMODE,",
        ascii_read_prefix="SR,TMODE",
        allowed_values=("continuous", "encoder", "external_do"),
    ),
}


def format_command(cmd: str) -> bytes:
    """Formata comando ASCII com terminador CR+LF."""
    cleaned = cmd.strip()
    if not cleaned:
        raise ValueError("Comando ASCII vazio.")
    if "\r" in cleaned or "\n" in cleaned:
        raise ValueError("Comando ASCII não pode conter quebras de linha embutidas.")
    return (cleaned + DELIMITER).encode("ascii")


def parse_response(raw: str) -> Dict[str, Any]:
    """Interpreta resposta ASCII do LJ-X8000 (ex.: 'T1' ou 'M0,+004.52,+002.18' ou 'ER,PW,22')."""
    text = raw.strip()
    if not text:
        return {"ok": False, "raw": "", "error": "Resposta vazia do controlador."}

    parts = [p.strip() for p in text.split(",")]
    head = parts[0].upper()
    if head == "ER":
        failed_cmd = parts[1] if len(parts) > 1 else "?"
        code = parts[2] if len(parts) > 2 else "?"
        detail = KEYENCE_ERROR_CODES.get(code, "Código de erro não mapeado no catálogo local.")
        return {
            "ok": False,
            "raw": text,
            "command": failed_cmd,
            "error_code": code,
            "error": f"Erro LJ-X8000 ({code}) no comando '{failed_cmd}': {detail}",
        }

    return {
        "ok": True,
        "raw": text,
        "command": head,
        "fields": parts[1:],
    }


def is_read_only_command(cmd: str) -> bool:
    """Retorna True se o prefixo do comando for somente-leitura."""
    head = cmd.strip().split(",")[0].upper()
    return head in READ_ONLY_COMMANDS


def validate_parameter_updates(updates: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Valida e normaliza um dicionário de alterações de parâmetros contra o catálogo seguro."""
    normalized: Dict[str, Any] = {}
    errors: List[str] = []

    if not isinstance(updates, dict) or not updates:
        return {}, ["Informe ao menos um parâmetro em 'parameters'."]

    for key, val in updates.items():
        spec = PARAMETER_CATALOG.get(key)
        if spec is None:
            valid_keys = ", ".join(sorted(PARAMETER_CATALOG.keys()))
            errors.append(f"Parâmetro desconhecido '{key}'. Suportados: {valid_keys}.")
            continue

        if spec.value_type == "str":
            sval = str(val).strip().lower()
            if spec.allowed_values and sval not in spec.allowed_values:
                errors.append(
                    f"Valor inválido '{val}' para '{key}'. Permitidos: {list(spec.allowed_values)}."
                )
                continue
            normalized[key] = sval
        elif spec.value_type == "int":
            try:
                ival = int(val)
            except (TypeError, ValueError):
                errors.append(f"Parâmetro '{key}' exige número inteiro (recebido: {val!r}).")
                continue
            if ival < int(spec.min_value) or ival > int(spec.max_value):
                errors.append(
                    f"Parâmetro '{key}'={ival} fora da faixa segura [{int(spec.min_value)}, {int(spec.max_value)}] {spec.unit}."
                )
                continue
            normalized[key] = ival
        else:
            try:
                fval = float(val)
            except (TypeError, ValueError):
                errors.append(f"Parâmetro '{key}' exige número real (recebido: {val!r}).")
                continue
            if fval < spec.min_value or fval > spec.max_value:
                errors.append(
                    f"Parâmetro '{key}'={fval} fora da faixa segura [{spec.min_value}, {spec.max_value}] {spec.unit}."
                )
                continue
            normalized[key] = round(fval, 4)

    return normalized, errors


def build_program_switch_command(program_number: int, sd_slot: int = 1) -> str:
    """Comando Non-Procedural padrão da série LJ-X para trocar programa (PW,<sd>,<prog>)."""
    return f"PW,{sd_slot},{int(program_number):03d}"


def build_parameter_write_command(key: str, value: Any) -> str:
    """Gera o comando ASCII correspondente para escrita de um parâmetro do catálogo."""
    spec = PARAMETER_CATALOG[key]
    if key == "program_number":
        return build_program_switch_command(int(value))
    return f"{spec.ascii_write_prefix}{value}"
