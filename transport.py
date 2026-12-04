"""Camada de transporte plugável para o perfilômetro Keyence LJ-X8000.

Implementações disponíveis:
1. TcpNonProceduralTransport: cliente TCP/IP puro (stdlib `socket`) para porta 8500.
2. MockLJX8000Transport: simulador offline realista de cordões de PU 40 (para desenvolvimento
   e testes sem hardware conectado na rede).
3. LJX8SDKTransport: stub pronto para plugar a DLL oficial da Keyence (`LJX8_IF.dll` / `LJ-H2X`)
   quando houver necessidade de streaming binário de alta velocidade (porta 24692).
"""
from __future__ import annotations

import abc
import math
import random
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from protocol import (
    PARAMETER_CATALOG,
    build_parameter_write_command,
    format_command,
    parse_response,
)


class LJX8000Transport(abc.ABC):
    """Interface abstrata de comunicação com o controlador Keyence LJ-X8000."""

    mode_name: str = "abstract"

    @abc.abstractmethod
    def get_status(self) -> Dict[str, Any]:
        ...

    @abc.abstractmethod
    def send_raw(self, command: str) -> Dict[str, Any]:
        ...

    @abc.abstractmethod
    def trigger_scan(self, action: str = "single", duration_s: float = 0.0) -> Dict[str, Any]:
        ...

    @abc.abstractmethod
    def get_metrics(self) -> Dict[str, Any]:
        ...

    @abc.abstractmethod
    def get_parameters(self) -> Dict[str, Any]:
        ...

    @abc.abstractmethod
    def set_parameters(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        ...

    @abc.abstractmethod
    def capture_pointcloud(
        self,
        output_dir: Path,
        label: str = "scan",
        save_npy: bool = True,
        filename_stem: Optional[str] = None,
    ) -> Dict[str, Any]:
        ...


class TcpNonProceduralTransport(LJX8000Transport):
    """Cliente TCP/IP Non-Procedural (porta padrão 8500) sem dependências externas."""

    mode_name = "tcp"

    def __init__(
        self,
        host: str = "192.168.1.105",
        port: int = 8500,
        timeout_s: float = 5.0,
        ftp_inbox_dir: Optional[Path] = None,
        controller_ftp_pull: bool = True,
        controller_ftp_port: int = 21,
        controller_ftp_user: str = "anonymous",
        controller_ftp_password: str = "",
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self.ftp_inbox_dir = ftp_inbox_dir
        self.controller_ftp_pull = bool(controller_ftp_pull)
        self.controller_ftp_port = int(controller_ftp_port)
        self.controller_ftp_user = controller_ftp_user
        self.controller_ftp_password = controller_ftp_password
        self._last_error: Optional[str] = None
        self._cached_params: Dict[str, Any] = {
            "program_number": 0,
            "sampling_frequency_hz": 1000.0,
            "trigger_pitch_mm": 0.2,
            "exposure_us": 240.0,
            "batch_lines": 500,
            "laser_power_pct": 80.0,
            "trigger_mode": "continuous",
        }

    def _exchange(self, command: str) -> Dict[str, Any]:
        payload = format_command(command)
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_s) as sock:
                sock.settimeout(self.timeout_s)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.sendall(payload)
                buf = bytearray()
                while not buf.endswith(b"\n"):
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > 1024 * 1024:
                        break
            decoded = buf.decode("ascii", errors="replace")
            parsed = parse_response(decoded)
            self._last_error = None if parsed.get("ok") else parsed.get("error")
            return parsed
        except (OSError, socket.timeout) as exc:
            self._last_error = f"Falha TCP ({self.host}:{self.port}): {exc}"
            return {"ok": False, "error": self._last_error, "command": command}

    def get_status(self) -> Dict[str, Any]:
        vi = self._exchange("VI")
        rm = self._exchange("RM")
        connected = bool(vi.get("ok") or rm.get("ok"))
        controller_model = None
        firmware_version = None
        run_mode = None
        active_program = None
        sd_slot = None
        controller_clock = None

        if vi.get("ok") and vi.get("fields"):
            controller_model = vi["fields"][0]
            if len(vi["fields"]) >= 2:
                firmware_version = vi["fields"][1]

        if rm.get("ok") and rm.get("fields"):
            run_mode = "RUN" if rm["fields"][0] == "1" else f"SETUP ({rm['fields'][0]})"

        if connected:
            probe = self._exchange("PR")
            if probe.get("ok") and probe.get("fields"):
                if len(probe["fields"]) >= 2:
                    sd_slot = probe["fields"][0]
                try:
                    active_program = int(probe["fields"][-1])
                    self._cached_params["program_number"] = active_program
                except ValueError:
                    active_program = probe["fields"][-1]

            tr = self._exchange("TR")
            if tr.get("ok") and tr.get("fields"):
                controller_clock = "-".join(tr["fields"][:3]) + " " + ":".join(tr["fields"][3:])

        return {
            "ok": True,
            "mode": self.mode_name,
            "connected": connected,
            "host": self.host,
            "port": self.port,
            "controller_model": controller_model,
            "firmware_version": firmware_version,
            "run_mode": run_mode,
            "sd_slot": sd_slot,
            "active_program": active_program,
            "controller_clock": controller_clock,
            "last_error": self._last_error,
        }

    def send_raw(self, command: str) -> Dict[str, Any]:
        return self._exchange(command)

    def trigger_scan(self, action: str = "single", duration_s: float = 0.0) -> Dict[str, Any]:
        action_norm = action.strip().lower()
        if action_norm == "single":
            res = self._exchange("T1")
        elif action_norm == "start_batch":
            res = self._exchange("BS")
        elif action_norm == "stop_batch":
            res = self._exchange("BE")
        else:
            return {"ok": False, "error": f"Ação de disparo inválida: {action!r}. Use 'single', 'start_batch' ou 'stop_batch'."}
        if not res.get("ok"):
            return res
        return {
            "ok": True,
            "action": action_norm,
            "response": res.get("raw"),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }

    def get_metrics(self) -> Dict[str, Any]:
        # Primeiro atualiza o programa ativo via PR para buscar o resultado certo se M0 não existir no LJ-X8000-3D
        pr = self._exchange("PR")
        if pr.get("ok") and pr.get("fields"):
            try:
                self._cached_params["program_number"] = int(pr["fields"][-1])
            except ValueError:
                pass

        res = self._exchange("M0")
        if res.get("ok"):
            raw_fields = res.get("fields") or []
            numeric_values: List[Optional[float]] = []
            for field in raw_fields:
                try:
                    numeric_values.append(float(field))
                except ValueError:
                    numeric_values.append(None)
            metrics = {
                "out1_width_mm": numeric_values[0] if len(numeric_values) > 0 else None,
                "out2_height_mm": numeric_values[1] if len(numeric_values) > 1 else None,
                "out3_area_mm2": numeric_values[2] if len(numeric_values) > 2 else None,
                "raw_outputs": raw_fields,
            }
            return {
                "ok": True,
                "mode": self.mode_name,
                "source": "non_procedural_M0",
                "metrics": metrics,
                "raw": res.get("raw"),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

        if self.controller_ftp_pull:
            from ftp_receiver import pull_latest_result_metrics

            pulled = pull_latest_result_metrics(
                host=self.host,
                program_number=int(self._cached_params.get("program_number", 0)),
                port=self.controller_ftp_port,
                username=self.controller_ftp_user,
                password=self.controller_ftp_password,
                timeout_s=self.timeout_s,
            )
            if pulled.get("ok"):
                return {
                    **pulled,
                    "mode": self.mode_name,
                    "program_number": int(self._cached_params.get("program_number", 0)),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }
            return pulled

        return res

    def get_parameters(self) -> Dict[str, Any]:
        pr = self._exchange("PR")
        if pr.get("ok") and pr.get("fields"):
            try:
                self._cached_params["program_number"] = int(pr["fields"][-1])
            except ValueError:
                pass
        return {
            "ok": True,
            "mode": self.mode_name,
            "connected": bool(pr.get("ok")),
            "parameters": dict(self._cached_params),
            "note": (
                "No modo TCP Non-Procedural puro, 'program_number' é lido diretamente via comando 'PR'. "
                "Parâmetros internos adicionais dependem do mapeamento de comandos SW/SR do firmware ou da DLL LJX8_IF."
            ),
        }

    def set_parameters(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        results: Dict[str, Any] = {}
        all_ok = True
        for key, value in updates.items():
            cmd = build_parameter_write_command(key, value)
            resp = self._exchange(cmd)
            results[key] = {"command": cmd, "response": resp}
            if resp.get("ok"):
                self._cached_params[key] = value
            else:
                all_ok = False
        return {
            "ok": all_ok,
            "mode": self.mode_name,
            "applied": results,
            "parameters": dict(self._cached_params),
        }

    def capture_pointcloud(
        self,
        output_dir: Path,
        label: str = "scan",
        save_npy: bool = True,
        filename_stem: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Puxa o CSV mais recente do FTP do controlador (porta 21) ou lê do ftp_inbox local."""
        from ftp_receiver import convert_keyence_csv_to_xyz_artifacts, pull_latest_from_controller_ftp

        latest: Optional[Path] = None
        remote_info: Optional[Dict[str, Any]] = None

        if self.controller_ftp_pull:
            inbox_dest = self.ftp_inbox_dir or (output_dir.parent / "ftp_inbox")
            pulled = pull_latest_from_controller_ftp(
                host=self.host,
                dest_dir=inbox_dest,
                port=self.controller_ftp_port,
                username=self.controller_ftp_user,
                password=self.controller_ftp_password,
                timeout_s=max(self.timeout_s, 8.0),
            )
            if pulled.get("ok"):
                latest = Path(pulled["local_path"])
                remote_info = {
                    "remote_dir": pulled["remote_dir"],
                    "remote_file": pulled["remote_file"],
                }

        if latest is None and self.ftp_inbox_dir is not None and self.ftp_inbox_dir.exists():
            candidates = sorted(
                [p for p in self.ftp_inbox_dir.iterdir() if p.is_file() and p.suffix.lower() in {".csv", ".xyz", ".txt"}],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                latest = candidates[0]

        if latest is None:
            return {
                "ok": False,
                "error": (
                    f"Nenhum arquivo CSV/3D encontrado no SD do controlador ({self.host}:{self.controller_ftp_port}) "
                    f"nem em '{self.ftp_inbox_dir}'."
                ),
            }

        converted = convert_keyence_csv_to_xyz_artifacts(
            source_path=latest,
            output_dir=output_dir,
            label=label,
            save_npy=save_npy,
            x_pitch_mm=float(self._cached_params.get("x_pitch_mm", 0.005)),
            y_pitch_mm=float(self._cached_params.get("trigger_pitch_mm", 0.2)),
            filename_stem=filename_stem,
        )
        if remote_info and converted.get("ok"):
            converted["controller_ftp_source"] = remote_info
        return converted


class MockLJX8000Transport(LJX8000Transport):
    """Simulador offline realista do Keyence LJ-X8000 + LJ-X8060 medindo cordões de PU 40."""

    mode_name = "sim"

    def __init__(self, seed: int = 42) -> None:
        self._rng = random.Random(seed)
        self._batch_running = False
        self._scan_counter = 0
        self._params: Dict[str, Any] = {
            "program_number": 1,
            "sampling_frequency_hz": 1000.0,
            "trigger_pitch_mm": 0.5,
            "exposure_us": 240.0,
            "batch_lines": 120,
            "laser_power_pct": 80.0,
            "trigger_mode": "continuous",
        }
        self._last_metrics: Dict[str, Any] = {
            "out1_width_mm": 6.42,
            "out2_height_mm": 2.85,
            "out3_area_mm2": 13.91,
            "judgment": "OK",
        }

    def get_status(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "mode": self.mode_name,
            "connected": True,
            "host": "127.0.0.1 (sim)",
            "port": 8500,
            "active_program": self._params["program_number"],
            "batch_running": self._batch_running,
            "scans_completed": self._scan_counter,
            "head_model": "LJ-X8060 (simulado)",
            "controller_model": "LJ-X8000 (simulado)",
            "last_error": None,
        }

    def send_raw(self, command: str) -> Dict[str, Any]:
        cmd = command.strip().upper()
        if cmd == "PR":
            return {"ok": True, "raw": f"PR,1,{self._params['program_number']:03d}", "command": "PR", "fields": ["1", f"{self._params['program_number']:03d}"]}
        if cmd == "T1":
            self.trigger_scan("single")
            return {"ok": True, "raw": "T1", "command": "T1", "fields": []}
        if cmd == "M0":
            m = self._last_metrics
            raw = f"M0,+{m['out1_width_mm']:06.2f},+{m['out2_height_mm']:06.2f},+{m['out3_area_mm2']:06.2f}"
            return {"ok": True, "raw": raw, "command": "M0", "fields": [f"+{m['out1_width_mm']:.2f}", f"+{m['out2_height_mm']:.2f}", f"+{m['out3_area_mm2']:.2f}"]}
        if cmd.startswith("PW,"):
            parts = cmd.split(",")
            if len(parts) >= 3:
                self._params["program_number"] = int(parts[2])
                return {"ok": True, "raw": "PW", "command": "PW", "fields": []}
        return {"ok": True, "raw": f"{cmd.split(',')[0]},SIM_OK", "command": cmd.split(",")[0], "fields": ["SIM_OK"]}

    def trigger_scan(self, action: str = "single", duration_s: float = 0.0) -> Dict[str, Any]:
        action_norm = action.strip().lower()
        if action_norm not in {"single", "start_batch", "stop_batch"}:
            return {"ok": False, "error": f"Ação de disparo inválida: {action!r}."}

        if action_norm == "start_batch":
            self._batch_running = True
        elif action_norm == "stop_batch":
            self._batch_running = False
            self._scan_counter += 1
        else:
            self._scan_counter += 1

        # Gera variação realista de cordão de PU 40 (largura ~6.4 mm, altura ~2.8 mm)
        width = round(6.40 + self._rng.gauss(0.0, 0.12), 3)
        height = round(2.85 + self._rng.gauss(0.0, 0.08), 3)
        # Área de seção parabólica ~ (2/3) * largura * altura * fator de enchimento
        area = round((2.0 / 3.0) * width * height * 1.14, 3)
        self._last_metrics = {
            "out1_width_mm": width,
            "out2_height_mm": height,
            "out3_area_mm2": area,
            "judgment": "OK" if (5.0 <= width <= 8.5 and 2.0 <= height <= 4.0) else "NG",
        }
        return {
            "ok": True,
            "mode": self.mode_name,
            "action": action_norm,
            "batch_running": self._batch_running,
            "scan_index": self._scan_counter,
            "metrics": dict(self._last_metrics),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }

    def get_metrics(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "mode": self.mode_name,
            "metrics": dict(self._last_metrics),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }

    def get_parameters(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "mode": self.mode_name,
            "connected": True,
            "parameters": dict(self._params),
            "catalog": {
                k: {
                    "unit": v.unit,
                    "min": v.min_value,
                    "max": v.max_value,
                    "type": v.value_type,
                    "allowed": list(v.allowed_values) if v.allowed_values else None,
                }
                for k, v in PARAMETER_CATALOG.items()
            },
        }

    def set_parameters(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        for k, v in updates.items():
            self._params[k] = v
        return {
            "ok": True,
            "mode": self.mode_name,
            "applied": dict(updates),
            "parameters": dict(self._params),
        }

    def capture_pointcloud(
        self,
        output_dir: Path,
        label: str = "pu40_sim",
        save_npy: bool = True,
        filename_stem: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Gera nuvem 3D XYZ sintética (chapa metálica + cordão de PU 40) compatível com Motion Studio."""
        output_dir.mkdir(parents=True, exist_ok=True)
        if filename_stem:
            csv_path = output_dir / f"{filename_stem}.csv"
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_") or "scan"
            csv_path = output_dir / f"{safe_label}_{stamp}.csv"

        width_mm = float(self._last_metrics["out1_width_mm"])
        height_mm = float(self._last_metrics["out2_height_mm"])
        half_w = width_mm / 2.0
        n_x = 65  # faixa X de -8.0 a +8.0 mm (passo 0.25 mm)
        n_y = min(max(int(self._params.get("batch_lines", 120)), 20), 200)
        y_pitch = float(self._params.get("trigger_pitch_mm", 0.5))

        points: List[Tuple[float, float, float]] = []
        z_min, z_max = float("inf"), float("-inf")
        for iy in range(n_y):
            y = round(iy * y_pitch, 4)
            # Leve ondulação ao longo do comprimento do cordão
            h_local = height_mm * (1.0 + 0.03 * math.sin(2.0 * math.pi * iy / max(n_y, 1)))
            for ix in range(n_x):
                x = round(-8.0 + ix * 0.25, 4)
                if abs(x) <= half_w:
                    z_bead = h_local * (1.0 - (x / half_w) ** 2)
                else:
                    z_bead = 0.0
                z = round(z_bead + self._rng.gauss(0.0, 0.015), 4)
                points.append((x, y, z))
                if z < z_min:
                    z_min = z
                if z > z_max:
                    z_max = z

        with csv_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write("# Keyence LJ-X8000 (sim) XYZ point cloud in mm — compatível com HCR-14 Motion Studio\n")
            fh.write("x_mm,y_mm,z_mm\n")
            for x, y, z in points:
                fh.write(f"{x:.4f},{y:.4f},{z:.4f}\n")

        npy_path_str: Optional[str] = None
        if save_npy:
            try:
                import numpy as np  # type: ignore

                npy_path = csv_path.with_suffix(".npy")
                np.save(npy_path, np.asarray(points, dtype=np.float64))
                npy_path_str = str(npy_path)
            except ImportError:
                npy_path_str = None

        return {
            "ok": True,
            "mode": self.mode_name,
            "csv_path": str(csv_path),
            "npy_path": npy_path_str,
            "point_count": len(points),
            "grid_shape": [n_y, n_x],
            "bounds_mm": {
                "x_min": -8.0,
                "x_max": 8.0,
                "y_min": 0.0,
                "y_max": round((n_y - 1) * y_pitch, 4),
                "z_min": round(z_min, 4),
                "z_max": round(z_max, 4),
            },
            "estimated_bead": dict(self._last_metrics),
        }


class LJX8SDKTransport(LJX8000Transport):
    """Stub plugável para futura integração com `LJX8_IF.dll` (Keyence LJ-H2X SDK, portas 24691/24692)."""

    mode_name = "sdk"

    def __init__(self, host: str = "192.168.1.105", dll_path: str = "LJX8_IF.dll") -> None:
        self.host = host
        self.dll_path = dll_path

    def _not_installed(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "mode": self.mode_name,
            "error": (
                f"Backend SDK ({self.dll_path}) ainda não instalado. "
                "Baixe o pacote 'LJ-H2X / Python Communication Library' no portal da Keyence Brasil "
                "ou utilize mode='tcp' (porta 8500) / mode='sim'."
            ),
        }

    def get_status(self) -> Dict[str, Any]:
        return self._not_installed()

    def send_raw(self, command: str) -> Dict[str, Any]:
        return self._not_installed()

    def trigger_scan(self, action: str = "single", duration_s: float = 0.0) -> Dict[str, Any]:
        return self._not_installed()

    def get_metrics(self) -> Dict[str, Any]:
        return self._not_installed()

    def get_parameters(self) -> Dict[str, Any]:
        return self._not_installed()

    def set_parameters(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        return self._not_installed()

    def capture_pointcloud(
        self,
        output_dir: Path,
        label: str = "scan",
        save_npy: bool = True,
        filename_stem: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._not_installed()
