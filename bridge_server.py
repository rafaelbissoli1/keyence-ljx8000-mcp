"""Servidor Ponte HTTP REST + Receptor FTP + Auditoria para Keyence LJ-X8000.

Roda na porta padrão `127.0.0.1:8081` (para não conflitar com o bridge do HCR-14 na `:8080`),
permitindo que tanto o `mcp_server.py` quanto o HCR-14 Motion Studio conversem com o perfilômetro
de forma sincronizada e segura.
"""
from __future__ import annotations

import argparse
import json
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from analyzer import DEFAULT_TOLERANCES, allocate_reading_folder, analyze_reading
from ftp_receiver import (
    LightweightFTPReceiver,
    append_xyz_points_to_artifacts,
    convert_keyence_csv_to_xyz_artifacts,
    convert_keyence_height_png_to_xyz_artifacts,
    decode_keyence_height_png_points,
)
from protocol import is_read_only_command, validate_parameter_updates
from transport import (
    LJX8000Transport,
    LJX8SDKTransport,
    MockLJX8000Transport,
    TcpNonProceduralTransport,
)

BASE_DIR = Path(__file__).resolve().parent


def load_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    default_cfg: Dict[str, Any] = {
        "mode": "sim",
        "controller_host": "192.168.1.105",
        "controller_port": 8500,
        "socket_timeout_s": 5.0,
        "bridge_http_host": "127.0.0.1",
        "bridge_http_port": 8081,
        "auth_token": "ljx8000-ic-lea-local-4b9e21a7",
        "ftp_enabled": True,
        "auto_analyze_ftp_push": True,
        "stitch_ftp_sessions": True,
        "session_idle_timeout_s": 12.0,
        "ftp_host": "0.0.0.0",
        "ftp_port": 2121,
        "ftp_username": "keyence",
        "ftp_password": "ljx8000",
        "controller_ftp_pull": True,
        "controller_ftp_port": 21,
        "controller_ftp_user": "anonymous",
        "controller_ftp_password": "",
        "ftp_inbox_dir": str(BASE_DIR / "ftp_inbox"),
        "scans_dir": str(BASE_DIR / "scans"),
        "audit_log_path": str(BASE_DIR / "logs" / "ljx_audit.jsonl"),
        "sdk_dll_path": "LJX8_IF.dll",
        "tolerances": DEFAULT_TOLERANCES,
    }
    path = config_path or (BASE_DIR / "config.json")
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        default_cfg.update(loaded)
    return default_cfg


class LJX8000ControllerService:
    """Camada de serviço com travas de segurança (`dry_run`, `operator_confirmed`) e auditoria JSONL."""

    def __init__(self, config: Dict[str, Any], force_sim: bool = False) -> None:
        self.config = dict(config)
        self.mode = "sim" if force_sim else str(config.get("mode", "sim")).lower()
        self.scans_dir = Path(config.get("scans_dir", BASE_DIR / "scans"))
        self.storage_mode = str(config.get("storage_mode", "pc_folder"))
        self.ftp_inbox_dir = Path(config.get("ftp_inbox_dir", BASE_DIR / "ftp_inbox"))
        self.audit_log_path = Path(config.get("audit_log_path", BASE_DIR / "logs" / "ljx_audit.jsonl"))
        self._lock = threading.Lock()
        self.ftp_receiver: Optional[LightweightFTPReceiver] = None
        self._active_session: Optional[Dict[str, Any]] = None
        self._session_timer: Optional[threading.Timer] = None

        if self.mode == "sim":
            self.transport: LJX8000Transport = MockLJX8000Transport()
        elif self.mode == "tcp":
            self.transport = TcpNonProceduralTransport(
                host=str(config.get("controller_host", "192.168.1.105")),
                port=int(config.get("controller_port", 8500)),
                timeout_s=float(config.get("socket_timeout_s", 5.0)),
                ftp_inbox_dir=self.ftp_inbox_dir,
                controller_ftp_pull=bool(config.get("controller_ftp_pull", True)),
                controller_ftp_port=int(config.get("controller_ftp_port", 21)),
                controller_ftp_user=str(config.get("controller_ftp_user", "anonymous")),
                controller_ftp_password=str(config.get("controller_ftp_password", "")),
            )
        elif self.mode == "sdk":
            self.transport = LJX8SDKTransport(
                host=str(config.get("controller_host", "192.168.1.105")),
                dll_path=str(config.get("sdk_dll_path", "LJX8_IF.dll")),
            )
        else:
            raise ValueError(f"Modo de transporte desconhecido: {self.mode!r}. Use 'sim', 'tcp' ou 'sdk'.")

    def start_ftp_if_enabled(self) -> None:
        if self.config.get("ftp_enabled", False) and self.ftp_receiver is None:
            on_file = self._on_ftp_file_received if self.config.get("auto_analyze_ftp_push", True) else None
            on_quit = self._on_ftp_quit if (on_file and self.config.get("stitch_ftp_sessions", True)) else None
            self.ftp_receiver = LightweightFTPReceiver(
                inbox_dir=self.ftp_inbox_dir,
                host=str(self.config.get("ftp_host", "0.0.0.0")),
                port=int(self.config.get("ftp_port", 2121)),
                username=str(self.config.get("ftp_username", "keyence")),
                password=str(self.config.get("ftp_password", "ljx8000")),
                on_file_received=on_file,
                on_session_quit=on_quit,
            )
            self.ftp_receiver.start()

    def _cancel_session_timer_locked(self) -> None:
        if self._session_timer is not None:
            self._session_timer.cancel()
            self._session_timer = None

    def _arm_session_timer_locked(self) -> None:
        self._cancel_session_timer_locked()
        sess = self._active_session
        if not sess or sess.get("manual_lock"):
            return
        idle_s = float(self.config.get("session_idle_timeout_s", 12.0))
        if idle_s > 0:
            t = threading.Timer(idle_s, self._finalize_if_auto)
            t.daemon = True
            t.start()
            self._session_timer = t

    def _finalize_if_auto(self) -> None:
        with self._lock:
            if not self._active_session or self._active_session.get("manual_lock"):
                return
        self.finish_session()

    def _on_ftp_quit(self) -> None:
        with self._lock:
            if not self._active_session or self._active_session.get("manual_lock"):
                return
        self.finish_session()

    def start_session(self, label: str = "selante", manual_lock: bool = True) -> Dict[str, Any]:
        """Abre (ou trava) uma sessão contínua para agrupar todos os blocos na mesma pasta e CSV único."""
        with self._lock:
            if self._active_session is not None:
                self._active_session["manual_lock"] = bool(manual_lock)
                self._cancel_session_timer_locked()
                return {
                    "ok": True,
                    "already_active": True,
                    **self._session_snapshot_locked(),
                }
            reading_dir, date_fs, date_display, reading_num, prev_summary = allocate_reading_folder(self.scans_dir)
            safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_")
            stem = f"Leitura_{reading_num}_{date_fs}" + (f"_{safe_label}" if safe_label else "")
            csv_path = reading_dir / f"{stem}.csv"
            npy_path = reading_dir / f"{stem}.npy"
            self._active_session = {
                "reading_dir": reading_dir,
                "date_fs": date_fs,
                "date_display": date_display,
                "reading_number": reading_num,
                "reading_title": f"{date_display} - Leitura {reading_num}",
                "prev_summary": prev_summary,
                "csv_path": csv_path,
                "npy_path": npy_path,
                "y_offset_mm": 0.0,
                "total_points": 0,
                "blocks": [],
                "manual_lock": bool(manual_lock),
            }
            if not manual_lock:
                self._arm_session_timer_locked()
            return {"ok": True, "already_active": False, **self._session_snapshot_locked()}

    def _session_snapshot_locked(self) -> Dict[str, Any]:
        s = self._active_session
        if not s:
            return {"active": False}
        return {
            "active": True,
            "reading_title": s["reading_title"],
            "reading_folder": str(s["reading_dir"]),
            "csv_path": str(s["csv_path"]),
            "blocks_count": len(s["blocks"]),
            "total_points": s["total_points"],
            "y_length_mm": round(s["y_offset_mm"], 4),
            "manual_lock": s["manual_lock"],
        }

    def finish_session(self) -> Dict[str, Any]:
        """Fecha a sessão contínua atual e executa a análise completa sobre o selante inteiro."""
        with self._lock:
            self._cancel_session_timer_locked()
            sess = self._active_session
            if not sess:
                return {"ok": False, "error": "Nenhuma sessão contínua de leitura ativa no momento."}
            self._active_session = None

            if sess["total_points"] == 0 or not sess["csv_path"].exists():
                return {
                    "ok": False,
                    "reading_title": sess["reading_title"],
                    "error": "Sessão encerrada sem nenhum bloco de altura/perfil recebido.",
                }

            analysis = analyze_reading(
                csv_path=sess["csv_path"],
                reading_dir=sess["reading_dir"],
                date_display=sess["date_display"],
                reading_number=sess["reading_number"],
                tolerances=self.config.get("tolerances"),
                previous_summary_path=sess["prev_summary"],
            )

        res = {
            "ok": True,
            "reading_title": sess["reading_title"],
            "reading_folder": str(sess["reading_dir"]),
            "csv_path": str(sess["csv_path"]),
            "npy_path": str(sess["npy_path"]) if sess["npy_path"].exists() else None,
            "blocks_count": len(sess["blocks"]),
            "blocks": list(sess["blocks"]),
            "total_points": sess["total_points"],
            "analysis": analysis,
        }
        self._audit(
            "session_finished",
            {
                "reading_title": res["reading_title"],
                "reading_folder": res["reading_folder"],
                "blocks_count": res["blocks_count"],
                "total_points": res["total_points"],
            },
        )
        m = analysis.get("metrics") or {}
        w = (m.get("width_mm") or {}).get("mean", 0.0)
        h = (m.get("height_mm") or {}).get("mean", 0.0)
        a = (m.get("area_mm2") or {}).get("mean", 0.0)
        print(
            f"[sessão] Selante consolidado: {res['reading_title']} ({res['blocks_count']} blocos, "
            f"{res['total_points']} pts) -> Largura={w:.3f} mm | Altura={h:.3f} mm | Área={a:.3f} mm²",
            flush=True,
        )
        return res

    def append_block_to_session(self, source_path: Path, label: str = "selante") -> Dict[str, Any]:
        """Anexa um bloco PNG (`IMG_HEIGHT`) ou CSV à sessão ativa (criando-a se necessário) com Y contínuo."""
        with self._lock:
            if self._active_session is None:
                reading_dir, date_fs, date_display, reading_num, prev_summary = allocate_reading_folder(self.scans_dir)
                safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_")
                stem = f"Leitura_{reading_num}_{date_fs}" + (f"_{safe_label}" if safe_label else "")
                self._active_session = {
                    "reading_dir": reading_dir,
                    "date_fs": date_fs,
                    "date_display": date_display,
                    "reading_number": reading_num,
                    "reading_title": f"{date_display} - Leitura {reading_num}",
                    "prev_summary": prev_summary,
                    "csv_path": reading_dir / f"{stem}.csv",
                    "npy_path": reading_dir / f"{stem}.npy",
                    "y_offset_mm": 0.0,
                    "total_points": 0,
                    "blocks": [],
                    "manual_lock": False,
                }
            sess = self._active_session
            y_off = float(sess["y_offset_mm"])

            if source_path.suffix.lower() == ".png":
                decoded = decode_keyence_height_png_points(
                    source_path=source_path,
                    y_offset_mm=y_off,
                )
                if not decoded.get("ok"):
                    return decoded
                pts_arr = decoded["points"]
                pt_count = decoded["point_count"]
                next_y = float(decoded["next_y_offset_mm"])
            else:
                import numpy as np  # type: ignore

                tmp_conv = convert_keyence_csv_to_xyz_artifacts(
                    source_path=source_path,
                    output_dir=sess["reading_dir"],
                    label="_tmp",
                    save_npy=True,
                    filename_stem="_tmp_block",
                )
                if not tmp_conv.get("ok"):
                    return tmp_conv
                tmp_csv = Path(tmp_conv["csv_path"])
                tmp_npy = Path(tmp_conv["npy_path"]) if tmp_conv.get("npy_path") else None
                pts_arr = np.load(tmp_npy, allow_pickle=False) if tmp_npy and tmp_npy.exists() else np.loadtxt(tmp_csv, delimiter=",", skiprows=2)
                if pts_arr.ndim == 1:
                    pts_arr = pts_arr.reshape(1, -1)
                if len(pts_arr) < 5:
                    tmp_csv.unlink(missing_ok=True)
                    if tmp_npy:
                        tmp_npy.unlink(missing_ok=True)
                    return {"ok": False, "error": f"Bloco '{source_path.name}' com menos de 5 pontos."}
                pts_arr[:, 1] = pts_arr[:, 1] + y_off
                pt_count = int(len(pts_arr))
                next_y = float(np.max(pts_arr[:, 1])) + 0.2
                tmp_csv.unlink(missing_ok=True)
                if tmp_npy:
                    tmp_npy.unlink(missing_ok=True)

            total_pts = append_xyz_points_to_artifacts(
                pts_arr,
                csv_path=sess["csv_path"],
                npy_path=sess["npy_path"],
                header_comment=f"# Selante completo consolidado ({sess['reading_title']})",
            )
            sess["y_offset_mm"] = next_y
            sess["total_points"] = total_pts
            sess["blocks"].append(source_path.name)
            self._arm_session_timer_locked()
            snap = self._session_snapshot_locked()

        print(
            f"[sessão] Bloco #{snap['blocks_count']} anexado ({source_path.name}) -> "
            f"{snap['total_points']} pts acumulados em {sess['csv_path'].name}",
            flush=True,
        )
        return {"ok": True, "added_points": pt_count, **snap}

    def _on_ftp_file_received(self, path: Path, remote_path: str = "") -> None:
        try:
            remote_lower = remote_path.lower()
            name_upper = path.name.upper()

            # Ignora arquivos de resultados escalares (/result/*.txt) e imagens de intensidade (grayscale)
            if "/result/" in remote_lower or path.suffix.lower() == ".txt":
                print(f"[ftp-push] Arquivo de resultados salvo em inbox: {path.name}", flush=True)
                return
            if "INTENSITY" in name_upper:
                print(f"[ftp-push] Imagem de intensidade salva em inbox (ignorada na análise 3D): {path.name}", flush=True)
                return
            if path.suffix.lower() == ".png" and "HEIGHT" not in name_upper:
                return

            if self.config.get("stitch_ftp_sessions", True):
                res = self.append_block_to_session(path, label="selante")
                if not res.get("ok"):
                    print(f"[ftp-push] Aviso ao anexar '{path.name}': {res.get('error')}", flush=True)
                return

            res = self.process_received_file(path, label="ftp_push")
            if res.get("ok"):
                m = (res.get("analysis") or {}).get("metrics") or {}
                w = (m.get("width_mm") or {}).get("mean", 0.0)
                h = (m.get("height_mm") or {}).get("mean", 0.0)
                a = (m.get("area_mm2") or {}).get("mean", 0.0)
                print(
                    f"[ftp-push] Leitura processada automaticamente: {res['reading_title']} "
                    f"({path.name}) -> Largura={w:.3f} mm | Altura={h:.3f} mm | Área={a:.3f} mm²",
                    flush=True,
                )
            else:
                print(f"[ftp-push] Aviso ao processar '{path.name}': {res.get('error')}", flush=True)
        except Exception as exc:
            print(f"[ftp-push] Erro ao processar '{path.name}': {exc}", flush=True)

    def process_received_file(self, source_path: Path, label: str = "ftp_push") -> Dict[str, Any]:
        """Converte um CSV ou PNG de altura recebido em `ftp_inbox/`, cria `DD-MM-AA - Leitura N` e executa a análise completa."""
        with self._lock:
            reading_dir, date_fs, date_display, reading_num, prev_summary = allocate_reading_folder(self.scans_dir)
            safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_")
            stem = f"Leitura_{reading_num}_{date_fs}" + (f"_{safe_label}" if safe_label else "")
            if source_path.suffix.lower() == ".png":
                conv = convert_keyence_height_png_to_xyz_artifacts(
                    source_path=source_path,
                    output_dir=reading_dir,
                    label=label,
                    save_npy=True,
                    filename_stem=stem,
                )
            else:
                conv = convert_keyence_csv_to_xyz_artifacts(
                    source_path=source_path,
                    output_dir=reading_dir,
                    label=label,
                    save_npy=True,
                    x_pitch_mm=0.005,
                    y_pitch_mm=0.2,
                    filename_stem=stem,
                )
            if not conv.get("ok"):
                return conv
            if int(conv.get("point_count", 0)) < 5:
                return {
                    "ok": False,
                    "error": (
                        f"Arquivo '{source_path.name}' contém apenas {conv.get('point_count', 0)} ponto(s) "
                        "(provavelmente arquivo de métricas escalares `result/*.txt`, não perfil/nuvem 3D)."
                    ),
                }
            analysis = analyze_reading(
                csv_path=Path(conv["csv_path"]),
                reading_dir=reading_dir,
                date_display=date_display,
                reading_number=reading_num,
                tolerances=self.config.get("tolerances"),
                previous_summary_path=prev_summary,
            )

        combined = {
            **conv,
            "reading_folder": str(reading_dir),
            "reading_title": f"{date_display} - Leitura {reading_num}",
            "reading_number": reading_num,
            "analysis": analysis,
        }
        self._audit(
            "ftp_push_analyzed",
            {
                "source_file": str(source_path),
                "reading_title": combined["reading_title"],
                "reading_folder": str(reading_dir),
                "ok": True,
            },
        )
        return combined

    def stop_ftp(self) -> None:
        with self._lock:
            self._cancel_session_timer_locked()
        if self.ftp_receiver is not None:
            self.ftp_receiver.stop()
            self.ftp_receiver = None

    def _audit(self, event: str, payload: Dict[str, Any]) -> None:
        self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "mode": self.mode,
            "event": event,
            **payload,
        }
        with self.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            st = self.transport.get_status()
        st["ftp_receiver"] = {
            "enabled": bool(self.config.get("ftp_enabled", False)),
            "running": bool(self.ftp_receiver and self.ftp_receiver.running),
            "port": self.ftp_receiver.port if self.ftp_receiver else int(self.config.get("ftp_port", 2121)),
            "inbox_dir": str(self.ftp_inbox_dir),
            "received_count": len(self.ftp_receiver.received_files) if self.ftp_receiver else 0,
        }
        st["scans_dir"] = str(self.scans_dir)
        st["storage_mode"] = self.storage_mode
        return st

    def set_storage(self, storage_mode: str = "pc_folder", scans_dir: Optional[str] = None) -> Dict[str, Any]:
        mode = "usb_controller" if str(storage_mode).strip().lower() == "usb_controller" else "pc_folder"
        with self._lock:
            self.storage_mode = mode
            if mode == "pc_folder" and scans_dir:
                p = Path(str(scans_dir).strip()).expanduser()
                if not p.is_absolute():
                    return {"ok": False, "error": "Informe o caminho completo da pasta no computador."}
                p.mkdir(parents=True, exist_ok=True)
                self.scans_dir = p
                self.config["scans_dir"] = str(p)
        self._audit("set_storage", {"storage_mode": self.storage_mode, "scans_dir": str(self.scans_dir)})
        return {"ok": True, "storage_mode": self.storage_mode, "scans_dir": str(self.scans_dir)}

    def trigger_scan(self, action: str = "single", duration_s: float = 0.0) -> Dict[str, Any]:
        with self._lock:
            res = self.transport.trigger_scan(action=action, duration_s=duration_s)
        self._audit("trigger_scan", {"action": action, "ok": res.get("ok", False)})
        return res

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            return self.transport.get_metrics()

    def get_parameters(self) -> Dict[str, Any]:
        with self._lock:
            return self.transport.get_parameters()

    def set_parameters(
        self,
        parameters: Dict[str, Any],
        dry_run: bool = True,
        operator_confirmed: bool = False,
    ) -> Dict[str, Any]:
        normalized, errors = validate_parameter_updates(parameters)
        if errors:
            return {"ok": False, "dry_run": dry_run, "errors": errors}

        with self._lock:
            before_resp = self.transport.get_parameters()
            before_params = dict(before_resp.get("parameters") or {})
            diff = {
                k: {"before": before_params.get(k), "after": v}
                for k, v in normalized.items()
            }

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "would_apply": diff,
                    "message": (
                        "Validação concluída sem alterar o controlador. "
                        "Para aplicar, chame novamente com dry_run=false e operator_confirmed=true."
                    ),
                }

            if not operator_confirmed:
                return {
                    "ok": False,
                    "dry_run": False,
                    "error": (
                        "Escrita bloqueada por segurança: alterar parâmetros no LJ-X8000 exige "
                        "operator_confirmed=true após revisão do dry_run."
                    ),
                    "pending_diff": diff,
                }

            apply_resp = self.transport.set_parameters(normalized)

        self._audit(
            "set_parameters",
            {"diff": diff, "ok": apply_resp.get("ok", False)},
        )
        return {
            **apply_resp,
            "dry_run": False,
            "diff": diff,
        }

    def download_pointcloud(self, label: str = "pu40_scan", save_npy: bool = True) -> Dict[str, Any]:
        with self._lock:
            reading_dir, date_fs, date_display, reading_num, prev_summary = allocate_reading_folder(self.scans_dir)
            safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_")
            stem = f"Leitura_{reading_num}_{date_fs}" + (f"_{safe_label}" if safe_label and safe_label != "pu40_scan" else "")
            res = self.transport.capture_pointcloud(
                output_dir=reading_dir,
                label=label,
                save_npy=save_npy,
                filename_stem=stem,
            )
            if not res.get("ok"):
                return res

            analysis = analyze_reading(
                csv_path=Path(res["csv_path"]),
                reading_dir=reading_dir,
                date_display=date_display,
                reading_number=reading_num,
                tolerances=self.config.get("tolerances"),
                previous_summary_path=prev_summary,
            )

        combined = {
            **res,
            "reading_folder": str(reading_dir),
            "reading_title": f"{date_display} - Leitura {reading_num}",
            "reading_number": reading_num,
            "analysis": analysis,
        }
        self._audit(
            "download_pointcloud",
            {
                "label": label,
                "reading_title": combined["reading_title"],
                "ok": combined.get("ok", False),
                "status": analysis.get("status"),
                "csv_path": res.get("csv_path"),
            },
        )
        return combined

    def send_raw_command(self, command: str, operator_confirmed: bool = False) -> Dict[str, Any]:
        read_only = is_read_only_command(command)
        if not read_only and not operator_confirmed:
            return {
                "ok": False,
                "error": (
                    f"Comando '{command}' pode alterar estado/parâmetros do controlador. "
                    "Reenvie com operator_confirmed=true após confirmação explícita."
                ),
            }
        with self._lock:
            res = self.transport.send_raw(command)
        self._audit("raw_command", {"command": command, "read_only": read_only, "ok": res.get("ok", False)})
        return res

    def list_scans(self, limit: int = 20) -> Dict[str, Any]:
        if not self.scans_dir.exists():
            return {"ok": True, "scans_dir": str(self.scans_dir), "readings": [], "files": []}
        reading_dirs = sorted(
            [p for p in self.scans_dir.iterdir() if p.is_dir()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[: max(1, min(int(limit), 100))]
        readings: List[Dict[str, Any]] = []
        for rdir in reading_dirs:
            summary_path = rdir / "resumo_analise.json"
            status = None
            conforme = None
            if summary_path.exists():
                try:
                    data = json.loads(summary_path.read_text(encoding="utf-8"))
                    status = data.get("status")
                    conforme = data.get("conforme")
                except Exception:
                    pass
            readings.append(
                {
                    "folder_name": rdir.name,
                    "path": str(rdir),
                    "status": status,
                    "conforme": conforme,
                    "files": sorted(p.name for p in rdir.iterdir() if p.is_file()),
                }
            )
        loose_files = sorted(
            [p for p in self.scans_dir.iterdir() if p.is_file() and p.suffix.lower() in {".csv", ".npy", ".xyz"}],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[: max(1, min(int(limit), 100))]
        return {
            "ok": True,
            "scans_dir": str(self.scans_dir),
            "readings": readings,
            "files": [
                {
                    "name": p.name,
                    "path": str(p),
                    "size_bytes": p.stat().st_size,
                    "modified_utc": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                }
                for p in loose_files
            ],
        }


def make_http_server(service: LJX8000ControllerService) -> ThreadingHTTPServer:
    auth_token = str(service.config.get("auth_token", ""))

    class BridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not auth_token:
                return True
            header = self.headers.get("Authorization", "")
            if header == f"Bearer {auth_token}":
                return True
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Token Bearer inválido ou ausente."})
            return False

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            if self.path == "/status":
                self._send_json(200, service.get_status())
            elif self.path == "/metrics":
                self._send_json(200, service.get_metrics())
            elif self.path == "/parameters":
                self._send_json(200, service.get_parameters())
            elif self.path.startswith("/scans"):
                self._send_json(200, service.list_scans())
            else:
                self._send_json(404, {"ok": False, "error": f"Rota GET desconhecida: {self.path}"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            try:
                body = self._read_json()
            except json.JSONDecodeError as exc:
                self._send_json(400, {"ok": False, "error": f"JSON inválido: {exc}"})
                return

            if self.path == "/trigger":
                res = service.trigger_scan(
                    action=str(body.get("action", "single")),
                    duration_s=float(body.get("duration_s", 0.0)),
                )
            elif self.path == "/parameters":
                res = service.set_parameters(
                    parameters=body.get("parameters") or {},
                    dry_run=bool(body.get("dry_run", True)),
                    operator_confirmed=bool(body.get("operator_confirmed", False)),
                )
            elif self.path == "/pointcloud":
                res = service.download_pointcloud(
                    label=str(body.get("label", "pu40_scan")),
                    save_npy=bool(body.get("save_npy", True)),
                )
            elif self.path == "/session/start":
                res = service.start_session(
                    label=str(body.get("label", "selante")),
                    manual_lock=bool(body.get("manual_lock", True)),
                )
            elif self.path == "/session/finish":
                res = service.finish_session()
            elif self.path == "/storage":
                res = service.set_storage(
                    storage_mode=str(body.get("storage_mode", "pc_folder")),
                    scans_dir=body.get("scans_dir"),
                )
            elif self.path == "/raw":
                res = service.send_raw_command(
                    command=str(body.get("command", "")),
                    operator_confirmed=bool(body.get("operator_confirmed", False)),
                )
            else:
                self._send_json(404, {"ok": False, "error": f"Rota POST desconhecida: {self.path}"})
                return

            status = 200 if res.get("ok", False) else 400
            self._send_json(status, res)

    host = str(service.config.get("bridge_http_host", "127.0.0.1"))
    port = int(service.config.get("bridge_http_port", 8081))
    return ThreadingHTTPServer((host, port), BridgeHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Servidor Ponte HTTP + FTP para Keyence LJ-X8000.")
    parser.add_argument("--config", type=Path, default=None, help="Caminho para config.json")
    parser.add_argument("--sim", action="store_true", help="Força modo simulador offline (--sim)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    service = LJX8000ControllerService(cfg, force_sim=args.sim)
    service.start_ftp_if_enabled()
    server = make_http_server(service)
    host, port = server.server_address
    print(f"[keyence-ljx8000-bridge] Modo={service.mode} | HTTP=http://{host}:{port} | FTP={'ON' if service.ftp_receiver else 'OFF'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.stop_ftp()


if __name__ == "__main__":
    main()
