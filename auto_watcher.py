"""Monitor automático (watcher) para extração e análise contínua do Keyence LJ-X8000.

Monitora periodicamente o servidor FTP interno do controlador (porta 21, pastas
`/SD2/lj-x3d/savedata` e `/SD1/lj-x3d/savedata`). Assim que um novo arquivo `.csv`
aparece e estabiliza de tamanho (indicando término da gravação no SD), o watcher:
1. Baixa o arquivo para `ftp_inbox/`;
2. Cria automaticamente a pasta `DD-MM-AA - Leitura N` em `scans/`;
3. Converte para `.csv` + `.npy` (XYZ em mm);
4. Executa a análise com Plano Zero automático, gera o gráfico 300 DPI,
   o script `analisar_leitura.py` e o relatório comparativo `relatorio_leitura.md`.
"""
from __future__ import annotations

import argparse
import ftplib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from analyzer import allocate_reading_folder, analyze_reading
from bridge_server import load_config
from ftp_receiver import convert_keyence_csv_to_xyz_artifacts

DEFAULT_REMOTE_DIRS: Tuple[str, ...] = ("/SD2/lj-x3d/savedata", "/SD1/lj-x3d/savedata")


def _parse_ftp_list_sizes(lines: List[str]) -> Dict[str, Optional[int]]:
    """Extrai `{filename: size_bytes}` de linhas `LIST` padrão FTP."""
    out: Dict[str, Optional[int]] = {}
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        name = parts[-1]
        if name in {".", ".."}:
            continue
        size: Optional[int] = None
        if len(parts) >= 9 and parts[4].isdigit():
            size = int(parts[4])
        out[name] = size
    return out


class LJX8000AutoWatcher:
    """Observador incremental do cartão SD do controlador LJ-X8000 via FTP (porta 21)."""

    def __init__(
        self,
        config: Dict[str, Any],
        state_path: Optional[Path] = None,
        remote_dirs: Sequence[str] = DEFAULT_REMOTE_DIRS,
        poll_interval_s: float = 3.0,
        stability_wait_s: float = 0.8,
        on_reading: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.config = dict(config)
        self.host = str(config.get("controller_host", "192.168.1.105"))
        self.ftp_port = int(config.get("controller_ftp_port", 21))
        self.ftp_user = str(config.get("controller_ftp_user", "anonymous"))
        self.ftp_password = str(config.get("controller_ftp_password", ""))
        self.timeout_s = float(config.get("socket_timeout_s", 8.0))
        self.scans_dir = Path(config["scans_dir"])
        self.ftp_inbox_dir = Path(config["ftp_inbox_dir"])
        self.audit_log_path = Path(config["audit_log_path"])
        self.state_path = state_path or (self.audit_log_path.parent / "watcher_state.json")
        self.remote_dirs = tuple(remote_dirs)
        self.poll_interval_s = float(poll_interval_s)
        self.stability_wait_s = float(stability_wait_s)
        self.on_reading = on_reading
        self.seen_files: Set[str] = set()
        self._initialized = False
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.seen_files = set(data.get("seen_files") or [])
                self._initialized = bool(data.get("initialized", True))
            except Exception:
                self.seen_files = set()
                self._initialized = False

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "initialized": self._initialized,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
            "seen_files": sorted(self.seen_files),
        }
        self.state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _list_remote_csvs(self, ftp: ftplib.FTP) -> List[Tuple[str, str, Optional[int]]]:
        found: List[Tuple[str, str, Optional[int]]] = []
        for rdir in self.remote_dirs:
            try:
                ftp.cwd(rdir)
                list_lines: List[str] = []
                ftp.retrlines("LIST", list_lines.append)
                sizes = _parse_ftp_list_sizes(list_lines)
                for name, sz in sizes.items():
                    if name.lower().endswith((".csv", ".xyz", ".txt")):
                        found.append((rdir, name, sz))
            except ftplib.all_errors:
                continue
        found.sort(key=lambda t: t[1])
        return found

    def poll_once(self) -> List[Dict[str, Any]]:
        """Executa um ciclo de verificação no SD do controlador e processa novos arquivos estáveis."""
        results: List[Dict[str, Any]] = []
        ftp = ftplib.FTP()
        try:
            ftp.connect(self.host, self.ftp_port, timeout=self.timeout_s)
            ftp.login(self.ftp_user, self.ftp_password)
            ftp.set_pasv(True)

            first_scan = self._list_remote_csvs(ftp)
            if not self._initialized:
                # Primeira execução: registra arquivos históricos já existentes para não reprocessar o passado
                for rdir, name, _ in first_scan:
                    self.seen_files.add(f"{rdir}/{name}")
                self._initialized = True
                self._save_state()
                print(
                    f"[watcher] Baseline inicial registrado ({len(self.seen_files)} arquivos existentes no SD). "
                    "Aguardando novas leituras...",
                    flush=True,
                )
                return []

            new_items = [(rdir, name, sz) for rdir, name, sz in first_scan if f"{rdir}/{name}" not in self.seen_files]
            if not new_items:
                return []

            # Aguarda um intervalo curto e confirma que o tamanho do arquivo estabilizou (fim de escrita no SD)
            if self.stability_wait_s > 0:
                time.sleep(self.stability_wait_s)
            second_scan = {(r, n): sz for r, n, sz in self._list_remote_csvs(ftp)}

            self.ftp_inbox_dir.mkdir(parents=True, exist_ok=True)
            for rdir, name, sz1 in new_items:
                key = f"{rdir}/{name}"
                sz2 = second_scan.get((rdir, name))
                if sz2 is None:
                    continue
                if sz1 is not None and sz2 != sz1:
                    # Arquivo ainda crescendo no SD; pega no próximo ciclo já completo
                    continue
                if sz2 == 0:
                    continue

                ftp.cwd(rdir)
                local_raw = self.ftp_inbox_dir / Path(name).name
                with local_raw.open("wb") as fh:
                    ftp.retrbinary(f"RETR {name}", fh.write)

                reading_dir, date_fs, date_display, reading_num, prev_summary = allocate_reading_folder(self.scans_dir)
                stem = f"Leitura_{reading_num}_{date_fs}"
                conv = convert_keyence_csv_to_xyz_artifacts(
                    source_path=local_raw,
                    output_dir=reading_dir,
                    label="auto",
                    save_npy=True,
                    x_pitch_mm=0.005,
                    y_pitch_mm=0.2,
                    filename_stem=stem,
                )
                if not conv.get("ok"):
                    self.seen_files.add(key)
                    self._save_state()
                    results.append({"ok": False, "remote_file": key, "error": conv.get("error")})
                    continue

                analysis = analyze_reading(
                    csv_path=Path(conv["csv_path"]),
                    reading_dir=reading_dir,
                    date_display=date_display,
                    reading_number=reading_num,
                    tolerances=self.config.get("tolerances"),
                    previous_summary_path=prev_summary,
                )

                record = {
                    "ok": True,
                    "remote_file": key,
                    "reading_title": f"{date_display} - Leitura {reading_num}",
                    "reading_folder": str(reading_dir),
                    "csv_path": conv["csv_path"],
                    "analysis": analysis,
                }
                self.seen_files.add(key)
                self._save_state()
                self._append_audit(record)
                results.append(record)

                m = analysis.get("metrics") or {}
                w = (m.get("width_mm") or {}).get("mean", 0.0)
                h = (m.get("height_mm") or {}).get("mean", 0.0)
                a = (m.get("area_mm2") or {}).get("mean", 0.0)
                print(
                    f"[watcher] Nova leitura processada: {record['reading_title']} "
                    f"({name}) -> Largura={w:.3f} mm | Altura={h:.3f} mm | Área={a:.3f} mm²",
                    flush=True,
                )
                if self.on_reading:
                    self.on_reading(record)

            return results
        except ftplib.all_errors as exc:
            print(f"[watcher] Aguardando controlador FTP ({self.host}:{self.ftp_port}): {exc}", flush=True)
            return []
        finally:
            try:
                ftp.quit()
            except Exception:
                pass

    def _append_audit(self, record: Dict[str, Any]) -> None:
        self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "event": "auto_watcher_reading",
            "remote_file": record["remote_file"],
            "reading_title": record["reading_title"],
            "reading_folder": record["reading_folder"],
        }
        with self.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def run_forever(self) -> None:
        print(
            f"[watcher] Monitorando {self.host}:{self.ftp_port} a cada {self.poll_interval_s:.1f}s "
            f"-> salvando em '{self.scans_dir}'",
            flush=True,
        )
        while True:
            self.poll_once()
            time.sleep(self.poll_interval_s)


def main() -> None:
    parser = argparse.ArgumentParser(description="Watcher automático do SD do Keyence LJ-X8000 (porta 21).")
    parser.add_argument("--config", type=Path, default=None, help="Caminho para config.json")
    parser.add_argument("--interval", type=float, default=3.0, help="Intervalo de verificação em segundos (padrão: 3.0)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    watcher = LJX8000AutoWatcher(cfg, poll_interval_s=args.interval)
    try:
        watcher.run_forever()
    except KeyboardInterrupt:
        print("[watcher] Encerrado pelo operador.", flush=True)


if __name__ == "__main__":
    main()
