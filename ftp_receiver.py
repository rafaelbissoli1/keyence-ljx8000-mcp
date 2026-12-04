"""Receptor FTP leve (stdlib pura) e conversor de CSV Keyence -> XYZ (mm) para o HCR-14 Motion Studio.

O controlador Keyence LJ-X8000 consegue enviar automaticamente arquivos de altura/perfil (.csv)
para um servidor FTP na mesma rede (ex.: PC em 192.168.1.x, porta 2121) ao concluir cada varredura,
eliminando a necessidade de DLL proprietária para transferir nuvens de pontos 3D.
"""
from __future__ import annotations

import ftplib
import io
import math
import queue
import socket
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


class LightweightFTPReceiver:
    """Servidor FTP mínimo (PASV + STOR) em Python puro para receber arquivos do LJ-X8000."""

    def __init__(
        self,
        inbox_dir: Path,
        host: str = "0.0.0.0",
        port: int = 2121,
        username: str = "keyence",
        password: str = "ljx8000",
        pasv_port_start: int = 2122,
        pasv_port_end: int = 2130,
        on_file_received: Optional[Callable[[Path, str], None]] = None,
        on_session_quit: Optional[Callable[[], None]] = None,
    ) -> None:
        self.inbox_dir = Path(inbox_dir)
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.pasv_port_start = int(pasv_port_start)
        self.pasv_port_end = int(pasv_port_end)
        self.on_file_received = on_file_received
        self.on_session_quit = on_session_quit
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._event_queue: "queue.Queue[Optional[Tuple[str, Any]]]" = queue.Queue()
        self._stop_event = threading.Event()
        self.received_files: List[str] = []

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self._stop_event.clear()
        self._event_queue = queue.Queue()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(5)
        srv.settimeout(0.5)
        self._sock = srv
        self.port = srv.getsockname()[1]
        self._worker_thread = threading.Thread(target=self._event_worker, name="ljx-ftp-worker", daemon=True)
        self._worker_thread.start()
        self._thread = threading.Thread(target=self._accept_loop, name="ljx-ftp-receiver", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._event_queue.put(None)
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=2.0)
            self._worker_thread = None

    def _event_worker(self) -> None:
        """Processa callbacks STOR e QUIT em ordem FIFO estrita (sem corrida entre blocos)."""
        while True:
            item = self._event_queue.get()
            if item is None:
                break
            kind, payload = item
            try:
                if kind == "file" and self.on_file_received is not None:
                    dest, remote_path = payload
                    self.on_file_received(dest, remote_path)
                elif kind == "quit" and self.on_session_quit is not None:
                    self.on_session_quit()
            except Exception:
                pass

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            print(f"[ftp] Conexão recebida de {addr[0]}:{addr[1]}", flush=True)
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def _handle_client(self, conn: socket.socket) -> None:
        data_srv: Optional[socket.socket] = None
        authed = False
        user_seen = ""
        current_cwd = "/"
        try:
            conn.settimeout(15.0)
            conn.sendall(b"220 Keyence LJ-X8000 Local FTP Receiver Ready\r\n")
            buf = b""
            while not self._stop_event.is_set():
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line_b, buf = buf.split(b"\n", 1)
                    line = line_b.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    parts = line.split(" ", 1)
                    cmd = parts[0].upper()
                    arg = parts[1].strip() if len(parts) > 1 else ""
                    if cmd == "PASS":
                        print(f"[ftp] <- PASS (len={len(arg)}, match={arg == self.password})", flush=True)
                    else:
                        print(f"[ftp] <- {line}", flush=True)

                    if cmd == "USER":
                        user_seen = arg
                        conn.sendall(b"331 Password required\r\n")
                    elif cmd == "PASS":
                        if (not self.username or user_seen == self.username) and (
                            not self.password or arg == self.password
                        ):
                            authed = True
                            conn.sendall(b"230 Login successful\r\n")
                        else:
                            conn.sendall(b"530 Login incorrect\r\n")
                    elif cmd == "SYST":
                        conn.sendall(b"215 UNIX Type: L8\r\n")
                    elif cmd == "TYPE":
                        conn.sendall(b"200 Type set\r\n")
                    elif cmd == "PWD" or cmd == "XPWD":
                        conn.sendall(f'257 "{current_cwd}" is current directory\r\n'.encode("utf-8", errors="replace"))
                    elif cmd == "CWD" or cmd == "XCWD":
                        if arg:
                            current_cwd = arg if arg.startswith("/") else f"{current_cwd.rstrip('/')}/{arg}"
                        conn.sendall(b"250 Directory changed\r\n")
                    elif cmd == "CDUP":
                        parent = str(Path(current_cwd).parent).replace("\\", "/")
                        current_cwd = parent if parent else "/"
                        conn.sendall(b"250 Directory changed\r\n")
                    elif cmd == "MKD" or cmd == "XMKD":
                        conn.sendall(f'257 "{arg or "/"}" created\r\n'.encode("utf-8", errors="replace"))
                    elif cmd == "FEAT":
                        conn.sendall(b"211-Features:\r\n PASV\r\n UTF8\r\n211 End\r\n")
                    elif cmd == "NOOP":
                        conn.sendall(b"200 NOOP ok\r\n")
                    elif cmd == "PASV":
                        if not authed:
                            conn.sendall(b"530 Not logged in\r\n")
                            continue
                        if data_srv is not None:
                            data_srv.close()
                        data_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        data_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        bound = False
                        if self.port != 0:
                            for cand_port in range(self.pasv_port_start, self.pasv_port_end + 1):
                                try:
                                    data_srv.bind(("0.0.0.0", cand_port))
                                    bound = True
                                    break
                                except OSError:
                                    continue
                        if not bound:
                            data_srv.bind(("0.0.0.0", 0))
                        data_srv.listen(1)
                        data_srv.settimeout(10.0)
                        local_ip = conn.getsockname()[0]
                        port = data_srv.getsockname()[1]
                        ip_parts = local_ip.replace(".", ",")
                        p1, p2 = port >> 8, port & 0xFF
                        conn.sendall(f"227 Entering Passive Mode ({ip_parts},{p1},{p2})\r\n".encode("ascii"))
                    elif cmd in {"LIST", "NLST"}:
                        if not authed:
                            conn.sendall(b"530 Not logged in\r\n")
                            continue
                        if data_srv is None:
                            conn.sendall(b"425 Use PASV first\r\n")
                            continue
                        conn.sendall(b"150 Opening ASCII mode data connection for file list\r\n")
                        data_conn, _ = data_srv.accept()
                        names = sorted(p.name for p in self.inbox_dir.iterdir() if p.is_file())
                        listing = ("\r\n".join(names) + ("\r\n" if names else "")).encode("utf-8", errors="replace")
                        with data_conn:
                            if listing:
                                data_conn.sendall(listing)
                        data_srv.close()
                        data_srv = None
                        conn.sendall(b"226 Transfer complete\r\n")
                    elif cmd in {"STOR", "APPE"}:
                        if not authed:
                            conn.sendall(b"530 Not logged in\r\n")
                            continue
                        if data_srv is None:
                            conn.sendall(b"425 Use PASV first\r\n")
                            continue
                        safe_name = Path(arg).name or f"ljx_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
                        remote_path = arg if arg.startswith("/") else f"{current_cwd.rstrip('/')}/{safe_name}"
                        dest = self.inbox_dir / safe_name
                        file_mode = "ab" if cmd == "APPE" else "wb"
                        conn.sendall(b"150 Opening data connection\r\n")
                        data_conn, _ = data_srv.accept()
                        with data_conn, dest.open(file_mode) as fh:
                            while True:
                                data = data_conn.recv(65536)
                                if not data:
                                    break
                                fh.write(data)
                        data_srv.close()
                        data_srv = None
                        self.received_files.append(str(dest))
                        conn.sendall(b"226 Transfer complete\r\n")
                        if self.on_file_received is not None and cmd == "STOR":
                            self._event_queue.put(("file", (dest, remote_path)))
                    elif cmd == "QUIT":
                        conn.sendall(b"221 Goodbye\r\n")
                        if self.on_session_quit is not None:
                            self._event_queue.put(("quit", None))
                        return
                    else:
                        conn.sendall(b"200 OK\r\n")
        except OSError:
            pass
        finally:
            if data_srv is not None:
                try:
                    data_srv.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass


def pull_latest_from_controller_ftp(
    host: str,
    dest_dir: Path,
    port: int = 21,
    username: str = "anonymous",
    password: str = "",
    remote_dirs: Sequence[str] = ("/SD2/lj-x3d/savedata", "/SD1/lj-x3d/savedata"),
    timeout_s: float = 8.0,
) -> Dict[str, Any]:
    """Conecta no servidor FTP interno do LJ-X8000 (porta 21) e baixa o CSV de perfil/3D mais recente."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    ftp = ftplib.FTP()
    try:
        ftp.connect(host, int(port), timeout=timeout_s)
        ftp.login(username, password)
        ftp.set_pasv(True)

        candidates: List[Tuple[str, str]] = []
        for rdir in remote_dirs:
            try:
                ftp.cwd(rdir)
                names = ftp.nlst()
            except ftplib.all_errors:
                continue
            for name in names:
                if name in {".", ".."}:
                    continue
                if name.lower().endswith((".csv", ".xyz", ".txt")):
                    candidates.append((rdir, name))

        if not candidates:
            return {
                "ok": False,
                "error": f"Nenhum arquivo CSV/XYZ encontrado nas pastas {list(remote_dirs)} do controlador ({host}:{port}).",
            }

        # Nomes Keyence seguem YYMMDD_HHMMSS_profile.csv; ordenar pelo nome pega o mais recente
        candidates.sort(key=lambda item: item[1])
        remote_dir, filename = candidates[-1]
        ftp.cwd(remote_dir)
        local_path = dest_dir / Path(filename).name
        with local_path.open("wb") as fh:
            ftp.retrbinary(f"RETR {filename}", fh.write)

        return {
            "ok": True,
            "remote_dir": remote_dir,
            "remote_file": filename,
            "local_path": str(local_path),
        }
    except ftplib.all_errors as exc:
        return {"ok": False, "error": f"Falha FTP ao ler SD do controlador ({host}:{port}): {exc}"}
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


def pull_latest_result_metrics(
    host: str,
    program_number: int = 0,
    port: int = 21,
    username: str = "anonymous",
    password: str = "",
    timeout_s: float = 8.0,
) -> Dict[str, Any]:
    """Lê o CSV de resultados mais recente em /SD2/lj-x3d/result/SD1_xxx (ou /SD1/...)."""
    prog_folder = f"SD1_{int(program_number):03d}"
    remote_dirs = (
        f"/SD2/lj-x3d/result/{prog_folder}",
        f"/SD1/lj-x3d/result/{prog_folder}",
    )
    ftp = ftplib.FTP()
    try:
        ftp.connect(host, int(port), timeout=timeout_s)
        ftp.login(username, password)
        ftp.set_pasv(True)

        candidates: List[Tuple[str, str]] = []
        for rdir in remote_dirs:
            try:
                ftp.cwd(rdir)
                names = ftp.nlst()
            except ftplib.all_errors:
                continue
            for name in names:
                if name.lower().endswith(".csv"):
                    candidates.append((rdir, name))

        # Fallback: se SD1_<prog> não existir (ex.: controlador em modo Setup onde PR falha),
        # procura o CSV mais recente em qualquer subpasta de /SD2/lj-x3d/result ou /SD1/lj-x3d/result
        if not candidates:
            for base_res in ("/SD2/lj-x3d/result", "/SD1/lj-x3d/result"):
                try:
                    ftp.cwd(base_res)
                    subdirs = [d for d in ftp.nlst() if d not in {".", ".."}]
                except ftplib.all_errors:
                    continue
                for sub in subdirs:
                    sub_path = f"{base_res}/{sub}"
                    try:
                        ftp.cwd(sub_path)
                        for name in ftp.nlst():
                            if name.lower().endswith(".csv"):
                                candidates.append((sub_path, name))
                    except ftplib.all_errors:
                        continue

        if not candidates:
            return {
                "ok": False,
                "error": f"Nenhum CSV de resultados encontrado em {list(remote_dirs)} ({host}:{port}).",
            }

        candidates.sort(key=lambda item: item[1])
        remote_dir, filename = candidates[-1]
        ftp.cwd(remote_dir)
        buf = io.BytesIO()
        ftp.retrbinary(f"RETR {filename}", buf.write)
        lines = [ln.strip() for ln in buf.getvalue().decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            return {"ok": False, "error": f"Arquivo de resultado '{filename}' vazio."}

        last_row = [p.strip() for p in lines[-1].replace(";", ",").split(",") if p.strip()]
        vals: List[Optional[float]] = []
        for tok in last_row:
            try:
                vals.append(float(tok))
            except ValueError:
                vals.append(None)

        return {
            "ok": True,
            "source": "controller_ftp_result",
            "remote_path": f"{remote_dir}/{filename}",
            "raw": lines[-1],
            "metrics": {
                "out1": vals[0] if len(vals) > 0 else None,
                "out2": vals[1] if len(vals) > 1 else None,
                "out3": vals[2] if len(vals) > 2 else None,
                "raw_outputs": last_row,
            },
        }
    except ftplib.all_errors as exc:
        return {"ok": False, "error": f"Falha FTP ao ler resultados ({host}:{port}): {exc}"}
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


def decode_keyence_height_png_points(
    source_path: Path,
    z_min_mm: float = -7.3,
    z_max_mm: float = 7.3,
    x_span_mm: float = 16.0,
    y_pitch_mm: float = 0.05,
    max_output_rows: int = 80,
    max_output_cols: int = 240,
    y_offset_mm: float = 0.0,
) -> Dict[str, Any]:
    """Decodifica PNG 16-bit de altura (`IMG_HEIGHT`) para array NumPy Nx3 `(x, y, z)` com offset Y."""
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError as exc:
        return {"ok": False, "error": f"OpenCV/NumPy necessários para decodificar PNG de altura: {exc}"}

    img = cv2.imread(str(source_path), cv2.IMREAD_UNCHANGED)
    if img is None or img.ndim != 2:
        return {"ok": False, "error": f"Não foi possível ler '{source_path.name}' como matriz 2D de altura."}

    n_rows, n_cols = img.shape
    row_step = max(1, math.ceil(n_rows / max(1, int(max_output_rows))))
    col_step = max(1, math.ceil(n_cols / max(1, int(max_output_cols))))

    sub = img[::row_step, ::col_step]
    valid = (sub > 0) & (sub < 32768)
    if not np.any(valid):
        return {"ok": False, "error": f"Imagem '{source_path.name}' não possui pixels válidos (1..32767)."}

    sr, sc = sub.shape
    x_pitch_eff = x_span_mm / max(n_cols - 1, 1)
    y_pitch_eff = y_pitch_mm * row_step

    xs_grid = ((np.arange(sc, dtype=np.float64) * col_step) - (n_cols - 1) / 2.0) * x_pitch_eff
    ys_grid = float(y_offset_mm) + np.arange(sr, dtype=np.float64) * y_pitch_eff
    gx, gy = np.meshgrid(xs_grid, ys_grid)

    z_span = float(z_max_mm) - float(z_min_mm)
    gz = float(z_min_mm) + (sub.astype(np.float64) / 32767.0) * z_span

    x_flat = np.round(gx[valid], 5)
    y_flat = np.round(gy[valid], 5)
    z_flat = np.round(gz[valid], 5)
    pts_arr = np.column_stack((x_flat, y_flat, z_flat))
    next_y_offset = float(y_offset_mm) + sr * y_pitch_eff

    return {
        "ok": True,
        "points": pts_arr,
        "point_count": int(len(pts_arr)),
        "source_shape": [int(n_rows), int(n_cols)],
        "sampled_shape": [int(sr), int(sc)],
        "next_y_offset_mm": round(next_y_offset, 5),
        "bounds_mm": {
            "x_min": float(np.min(x_flat)),
            "x_max": float(np.max(x_flat)),
            "y_min": float(np.min(y_flat)),
            "y_max": float(np.max(y_flat)),
            "z_min": float(np.min(z_flat)),
            "z_max": float(np.max(z_flat)),
        },
    }


def append_xyz_points_to_artifacts(
    pts_arr: Any,
    csv_path: Path,
    npy_path: Optional[Path] = None,
    header_comment: str = "# Nuvem XYZ consolidada (Keyence LJ-X8000)",
) -> int:
    """Anexa pontos Nx3 ao CSV existente (criando cabeçalho se novo) e atualiza o .npy consolidado."""
    import numpy as np  # type: ignore

    arr = np.asarray(pts_arr, dtype=np.float64)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not csv_path.exists() or csv_path.stat().st_size == 0

    with csv_path.open("a", encoding="utf-8", newline="\n") as fh:
        if is_new:
            fh.write(f"{header_comment}\n")
            fh.write("x_mm,y_mm,z_mm\n")
        np.savetxt(fh, arr, delimiter=",", fmt="%.5f")

    if npy_path is not None:
        if npy_path.exists():
            prev = np.load(npy_path, allow_pickle=False)
            merged = np.vstack((prev, arr))
        else:
            merged = arr
        np.save(npy_path, merged)
        return int(len(merged))
    return int(len(arr))


def convert_keyence_height_png_to_xyz_artifacts(
    source_path: Path,
    output_dir: Path,
    label: str = "height_3d",
    save_npy: bool = True,
    z_min_mm: float = -7.3,
    z_max_mm: float = 7.3,
    x_span_mm: float = 16.0,
    y_pitch_mm: float = 0.05,
    max_output_rows: int = 160,
    max_output_cols: int = 320,
    filename_stem: Optional[str] = None,
) -> Dict[str, Any]:
    """Converte imagem PNG 16-bit de altura do Keyence LJ-X8000 (`IMG_HEIGHT`) em nuvem XYZ (mm)."""
    decoded = decode_keyence_height_png_points(
        source_path=source_path,
        z_min_mm=z_min_mm,
        z_max_mm=z_max_mm,
        x_span_mm=x_span_mm,
        y_pitch_mm=y_pitch_mm,
        max_output_rows=max_output_rows,
        max_output_cols=max_output_cols,
        y_offset_mm=0.0,
    )
    if not decoded.get("ok"):
        return decoded

    output_dir.mkdir(parents=True, exist_ok=True)
    if filename_stem:
        csv_path = output_dir / f"{filename_stem}.csv"
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_") or "scan"
        csv_path = output_dir / f"{safe_label}_{stamp}.csv"

    npy_path = csv_path.with_suffix(".npy") if save_npy else None
    n_rows, n_cols = decoded["source_shape"]
    sr, sc = decoded["sampled_shape"]
    append_xyz_points_to_artifacts(
        decoded["points"],
        csv_path=csv_path,
        npy_path=npy_path,
        header_comment=f"# Convertido de {source_path.name} ({n_rows}x{n_cols} -> {sr}x{sc}) para XYZ (mm)",
    )

    return {
        "ok": True,
        "source_file": str(source_path),
        "csv_path": str(csv_path),
        "npy_path": str(npy_path) if npy_path is not None else None,
        "point_count": decoded["point_count"],
        "source_shape": decoded["source_shape"],
        "sampled_shape": decoded["sampled_shape"],
        "next_y_offset_mm": decoded["next_y_offset_mm"],
        "bounds_mm": decoded["bounds_mm"],
    }


def convert_keyence_csv_to_xyz_artifacts(
    source_path: Path,
    output_dir: Path,
    label: str = "scan",
    save_npy: bool = True,
    x_pitch_mm: float = 0.005,
    y_pitch_mm: float = 0.2,
    invalid_z_threshold: float = -99.0,
    max_z_threshold: float = 999.0,
    filename_stem: Optional[str] = None,
) -> Dict[str, Any]:
    """Converte CSV da Keyence (1-coluna 3200 pts, matriz 3D YxX ou XYZ) em artefatos `.csv`/`.npy`.

    Compatível diretamente com `hanwha-hcr14-mcp-bridge/profilometer_seams.py`.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lines = source_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()

    numeric_rows: List[List[float]] = []
    for line in raw_lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        tokens = [t.strip() for t in s.replace(";", ",").split(",") if t.strip()]
        vals: List[float] = []
        valid_row = True
        for tok in tokens:
            try:
                vals.append(float(tok))
            except ValueError:
                valid_row = False
                break
        if valid_row and vals:
            numeric_rows.append(vals)

    if not numeric_rows:
        return {"ok": False, "error": f"Arquivo '{source_path.name}' não contém dados numéricos válidos."}

    points: List[Tuple[float, float, float]] = []
    if all(len(r) == 3 for r in numeric_rows):
        # Formato já em XYZ (mm)
        for r in numeric_rows:
            if all(math.isfinite(v) for v in r) and invalid_z_threshold < r[2] < max_z_threshold:
                points.append((r[0], r[1], r[2]))
    elif all(len(r) == 1 for r in numeric_rows):
        # Perfil 2D único exportado pelo LJ-X8000 (ex.: 3200 linhas x 1 coluna de altura Z)
        n_pts = len(numeric_rows)
        x_center = (n_pts - 1) / 2.0
        pitch_x = x_pitch_mm if x_pitch_mm <= 0.05 else 0.005
        for ix, row in enumerate(numeric_rows):
            z = row[0]
            if math.isfinite(z) and invalid_z_threshold < z < max_z_threshold:
                x = round((ix - x_center) * pitch_x, 5)
                points.append((x, 0.0, round(z, 5)))
    else:
        # Matriz de altura 3D exportada pelo LJ-X8000 (cada linha = 1 perfil Y, cada coluna = ponto X)
        for iy, row in enumerate(numeric_rows):
            y = round(iy * y_pitch_mm, 5)
            n_cols = len(row)
            x_center = (n_cols - 1) / 2.0
            for ix, z in enumerate(row):
                if math.isfinite(z) and invalid_z_threshold < z < max_z_threshold:
                    x = round((ix - x_center) * x_pitch_mm, 5)
                    points.append((x, y, round(z, 5)))

    if not points:
        return {"ok": False, "error": f"Nenhum ponto válido acima do limiar Z > {invalid_z_threshold} mm."}

    if filename_stem:
        csv_path = output_dir / f"{filename_stem}.csv"
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_label = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label).strip("_") or "scan"
        csv_path = output_dir / f"{safe_label}_{stamp}.csv"

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    zs = [p[2] for p in points]

    with csv_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"# Convertido de {source_path.name} para XYZ (mm) — compatível com HCR-14 Motion Studio\n")
        fh.write("x_mm,y_mm,z_mm\n")
        for x, y, z in points:
            fh.write(f"{x:.5f},{y:.5f},{z:.5f}\n")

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
        "source_file": str(source_path),
        "csv_path": str(csv_path),
        "npy_path": npy_path_str,
        "point_count": len(points),
        "bounds_mm": {
            "x_min": min(xs),
            "x_max": max(xs),
            "y_min": min(ys),
            "y_max": max(ys),
            "z_min": min(zs),
            "z_max": max(zs),
        },
    }
