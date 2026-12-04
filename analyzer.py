"""Análise automática de leituras do perfilômetro Keyence LJ-X8000.

Para cada leitura exportada:
1. Cria a pasta `DD-MM-AA - Leitura N` dentro de `scans/`;
2. Calcula largura, altura e área transversal ao longo do eixo Y do cordão;
3. Avalia conformidade frente às tolerâncias configuradas em `config.json`;
4. Detecta tendências longitudinais (aumento/diminuição ao longo do cordão) e
   compara automaticamente com a leitura anterior do mesmo dia (`Leitura N-1`);
5. Gera o gráfico científico em 300 DPI (`nuvem_3d_e_perfil.png`), o relatório
   estruturado (`relatorio_leitura.md` + `resumo_analise.json`) e o script
   Python autônomo (`analisar_leitura.py`) dentro da pasta da leitura.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_TOLERANCES: Optional[Dict[str, Any]] = None

DEFAULT_TREND_THRESHOLD_PCT = 3.0


def allocate_reading_folder(
    scans_dir: Path,
    now: Optional[datetime] = None,
) -> Tuple[Path, str, str, int, Optional[Path]]:
    """Cria a próxima pasta `DD-MM-AA - Leitura N` do dia e retorna também o resumo da leitura anterior."""
    dt = now or datetime.now()
    date_fs = dt.strftime("%d-%m-%y")
    date_display = dt.strftime("%d/%m/%y")
    scans_dir.mkdir(parents=True, exist_ok=True)

    pattern = re.compile(rf"^{re.escape(date_fs)} - Leitura (\d+)$")
    existing_nums: List[int] = []
    for entry in scans_dir.iterdir():
        if entry.is_dir():
            m = pattern.match(entry.name)
            if m:
                existing_nums.append(int(m.group(1)))

    next_num = (max(existing_nums) + 1) if existing_nums else 1
    reading_dir = scans_dir / f"{date_fs} - Leitura {next_num}"
    reading_dir.mkdir(parents=True, exist_ok=True)

    prev_summary_path: Optional[Path] = None
    if next_num > 1:
        cand = scans_dir / f"{date_fs} - Leitura {next_num - 1}" / "resumo_analise.json"
        if cand.exists():
            prev_summary_path = cand

    return reading_dir, date_fs, date_display, next_num, prev_summary_path


def _load_xyz_csv(csv_path: Path) -> List[Tuple[float, float, float]]:
    pts: List[Tuple[float, float, float]] = []
    for line in csv_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in s.replace(";", ",").split(",")]
        if len(parts) < 3:
            continue
        try:
            x, y, z = float(parts[0]), float(parts[1]), float(parts[2])
        except ValueError:
            continue
        if math.isfinite(x) and math.isfinite(y) and math.isfinite(z):
            pts.append((x, y, z))
    return pts


def _fit_line_ols(xs: List[float], zs: List[float]) -> Tuple[float, float]:
    """Ajuste linear z = a*x + b por mínimos quadrados ordinários."""
    n = len(xs)
    if n < 2:
        z_med = sorted(zs)[n // 2] if zs else 0.0
        return 0.0, z_med
    mx = sum(xs) / n
    mz = sum(zs) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0, mz
    slope = sum((x - mx) * (z - mz) for x, z in zip(xs, zs)) / denom
    intercept = mz - slope * mx
    return slope, intercept


def fit_zero_plane_2d(xs_row: List[float], zs_row: List[float]) -> Dict[str, Any]:
    """Estima o Plano Zero (reta da chapa z = a*x + b) pelas bordas, corrigindo inclinação.

    Usa os extremos esquerdo e direito do perfil para estimativa inicial e refina
    iterativamente mantendo apenas os pontos do substrato próximos à linha base.
    """
    n = len(xs_row)
    if n < 6:
        z_med = sorted(zs_row)[n // 2] if zs_row else 0.0
        return {"slope": 0.0, "intercept": z_med, "tilt_deg": 0.0, "rmse_mm": 0.0, "inlier_count": n}

    edge_n = max(3, int(0.12 * n))
    left_pts = sorted(zip(xs_row[:edge_n], zs_row[:edge_n]), key=lambda t: t[1])
    right_pts = sorted(zip(xs_row[-edge_n:], zs_row[-edge_n:]), key=lambda t: t[1])

    # Mediana dos 50% pontos mais baixos em cada borda evita pegar borda do cordão se estiver deslocado
    left_low = left_pts[: max(2, len(left_pts) // 2)]
    right_low = right_pts[: max(2, len(right_pts) // 2)]
    x_l = sum(p[0] for p in left_low) / len(left_low)
    z_l = sum(p[1] for p in left_low) / len(left_low)
    x_r = sum(p[0] for p in right_low) / len(right_low)
    z_r = sum(p[1] for p in right_low) / len(right_low)

    if abs(x_r - x_l) > 1e-9:
        slope = (z_r - z_l) / (x_r - x_l)
        intercept = z_l - slope * x_l
    else:
        slope, intercept = 0.0, min(z_l, z_r)

    # Refinamento iterativo: retém pontos da chapa dentro de banda estreita em torno do plano
    inliers_x: List[float] = []
    inliers_z: List[float] = []
    for tol_band in (0.45, 0.25, 0.18):
        cand_x, cand_z = [], []
        for x, z in zip(xs_row, zs_row):
            res = z - (slope * x + intercept)
            if -tol_band <= res <= tol_band:
                cand_x.append(x)
                cand_z.append(z)
        if len(cand_x) >= max(6, int(0.08 * n)):
            inliers_x, inliers_z = cand_x, cand_z
            slope, intercept = _fit_line_ols(inliers_x, inliers_z)

    if not inliers_x:
        inliers_x = [p[0] for p in left_low + right_low]
        inliers_z = [p[1] for p in left_low + right_low]
        slope, intercept = _fit_line_ols(inliers_x, inliers_z)

    sq_err = [(z - (slope * x + intercept)) ** 2 for x, z in zip(inliers_x, inliers_z)]
    rmse = math.sqrt(sum(sq_err) / max(len(sq_err), 1))
    tilt_deg = math.degrees(math.atan(slope))
    return {
        "slope": slope,
        "intercept": intercept,
        "tilt_deg": tilt_deg,
        "rmse_mm": rmse,
        "inlier_count": len(inliers_x),
    }


def _fit_zero_plane_3d(
    slice_planes: List[Tuple[float, float, float]],
) -> Dict[str, Any]:
    """Consolida um plano 3D z = ax*x + ay*y + c a partir dos planos 2D por linha Y."""
    if not slice_planes:
        return {"ax": 0.0, "ay": 0.0, "c": 0.0, "tilt_x_deg": 0.0, "tilt_y_deg": 0.0, "rmse_mm": 0.0}
    ys = [p[0] for p in slice_planes]
    slopes = [p[1] for p in slice_planes]
    intercepts = [p[2] for p in slice_planes]
    ax = sorted(slopes)[len(slopes) // 2]
    ay, c = _fit_line_ols(ys, intercepts)
    return {
        "ax": round(ax, 6),
        "ay": round(ay, 6),
        "c": round(c, 5),
        "tilt_x_deg": round(math.degrees(math.atan(ax)), 3),
        "tilt_y_deg": round(math.degrees(math.atan(ay)), 3),
    }


def _classify_change(delta_pct: float, threshold_pct: float = 3.0) -> str:
    if delta_pct >= threshold_pct:
        return "AUMENTO"
    if delta_pct <= -threshold_pct:
        return "DIMINUIÇÃO"
    return "ESTÁVEL"


def _stats(values: List[float]) -> Dict[str, float]:
    n = len(values)
    if n == 0:
        return {"mean": 0.0, "std": 0.0, "cv_pct": 0.0, "min": 0.0, "max": 0.0}
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / max(n - 1, 1)
    std = math.sqrt(var)
    cv = (std / abs(mean) * 100.0) if abs(mean) > 1e-9 else 0.0
    return {
        "mean": round(mean, 4),
        "std": round(std, 4),
        "cv_pct": round(cv, 2),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
    }


def _generate_plot(
    pts: List[Tuple[float, float, float]],
    slice_y: List[float],
    widths: List[float],
    heights: List[float],
    areas: List[float],
    mean_profile_x: List[float],
    mean_profile_z: List[float],
    std_profile_z: List[float],
    raw_profile_x: List[float],
    raw_profile_z: List[float],
    zero_plane_line_z: List[float],
    output_png: Path,
    title: str,
    status_label: str,
    tilt_x_deg: float,
) -> Optional[str]:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
    except ImportError:
        return None

    arr = np.asarray(pts, dtype=np.float64)
    if len(arr) > 25000:
        step = max(1, len(arr) // 25000)
        arr_plot = arr[::step]
    else:
        arr_plot = arr

    fig = plt.figure(figsize=(13.5, 6.2), dpi=300)
    fig.suptitle(f"{title}  |  {status_label}", fontsize=11.5, fontweight="bold")

    # Painel 1: Nuvem de pontos 3D (ou perfil alinhado ao Plano Zero quando 2D único)
    if len(slice_y) > 1:
        ax3d = fig.add_subplot(1, 2, 1, projection="3d")
        sc = ax3d.scatter(
            arr_plot[:, 0],
            arr_plot[:, 1],
            arr_plot[:, 2],
            c=arr_plot[:, 2],
            cmap="viridis",
            s=3.5,
            alpha=0.85,
        )
        ax3d.set_title("Nuvem de Pontos 3D (Keyence LJ-X8000)", fontsize=10)
        ax3d.set_xlabel("X (mm)")
        ax3d.set_ylabel("Y (mm)")
        ax3d.set_zlabel("Z (mm)")
        cbar = fig.colorbar(sc, ax=ax3d, shrink=0.65, pad=0.1)
        cbar.set_label("Altura Z (mm)")
    else:
        ax_raw = fig.add_subplot(1, 2, 1)
        ax_raw.plot(raw_profile_x, raw_profile_z, color="#1B2A4A", linewidth=1.6, label="Perfil bruto Z(X)")
        ax_raw.plot(
            raw_profile_x,
            zero_plane_line_z,
            color="#D9381E",
            linestyle="--",
            linewidth=1.5,
            label=f"Plano Zero ({tilt_x_deg:+.2f}°)",
        )
        ax_raw.set_title("Perfil Bruto e Plano Zero Detectado", fontsize=10)
        ax_raw.set_xlabel("X (mm)")
        ax_raw.set_ylabel("Z original (mm)")
        ax_raw.grid(True, linestyle="--", alpha=0.35)
        ax_raw.legend(loc="upper right", fontsize=8.5)

    # Painel 2 (superior direito): Perfil transversal médio nivelado ao Plano Zero
    ax_prof = fig.add_subplot(2, 2, 2)
    px = np.asarray(mean_profile_x, dtype=np.float64)
    pz = np.asarray(mean_profile_z, dtype=np.float64)
    ps = np.asarray(std_profile_z, dtype=np.float64)
    ax_prof.axhline(0.0, color="#D9381E", linestyle="--", linewidth=1.0, label="Plano Zero (Z = 0)")
    ax_prof.plot(px, pz, color="#1B2A4A", linewidth=2.0, label="Perfil nivelado Z'(X)")
    if np.any(ps > 0):
        ax_prof.fill_between(px, pz - ps, pz + ps, color="#FF9C07", alpha=0.25, label="±1σ ao longo de Y")
    ax_prof.set_title("Seção Transversal Nivelada ao Plano Zero", fontsize=10)
    ax_prof.set_xlabel("X no plano (mm)")
    ax_prof.set_ylabel("Altura sobre Plano Zero (mm)")
    ax_prof.grid(True, linestyle="--", alpha=0.35)
    ax_prof.legend(loc="upper right", fontsize=8)

    # Painel 3 (inferior direito): Evolução longitudinal ou distribuição de altura Z (quando 2D único)
    ax_evo = fig.add_subplot(2, 2, 4)
    if len(slice_y) > 1:
        sy = np.asarray(slice_y, dtype=np.float64)
        ax_evo.plot(sy, widths, color="#1B2A4A", linewidth=1.6, label="Largura (mm)")
        ax_evo.plot(sy, heights, color="#FF9C07", linewidth=1.6, label="Altura (mm)")
        ax_evo.set_title("Evolução Longitudinal ao Longo do Cordão (Eixo Y)", fontsize=10)
        ax_evo.set_xlabel("Posição Y (mm)")
        ax_evo.set_ylabel("Largura / Altura (mm)")
        ax_evo.grid(True, linestyle="--", alpha=0.35)

        ax_area = ax_evo.twinx()
        ax_area.plot(sy, areas, color="#2E8B57", linewidth=1.4, linestyle="--", label="Área (mm²)")
        ax_area.set_ylabel("Área (mm²)", color="#2E8B57")
        ax_area.tick_params(axis="y", labelcolor="#2E8B57")

        lines1, labels1 = ax_evo.get_legend_handles_labels()
        lines2, labels2 = ax_area.get_legend_handles_labels()
        ax_evo.legend(lines1 + lines2, labels1 + labels2, loc="upper right", fontsize=8)
    else:
        ax_evo.hist(arr[:, 2], bins=40, color="#1B2A4A", edgecolor="#FF9C07", alpha=0.85)
        ax_evo.set_title("Distribuição de Cotas Z (Perfil 2D Único)", fontsize=10)
        ax_evo.set_xlabel("Altura Z (mm)")
        ax_evo.set_ylabel("Frequência (pontos)")
        ax_evo.grid(True, linestyle="--", alpha=0.35)

    fig.tight_layout(rect=[0, 0, 1, 0.94])
    fig.savefig(output_png, dpi=300)
    plt.close(fig)
    return str(output_png)


def _write_standalone_script(
    script_path: Path,
    csv_filename: str,
    reading_title: str,
    tolerances: Dict[str, Any],
) -> str:
    """Gera um script Python autocontido e comentado dentro da pasta da leitura."""
    code = f'''"""Script autônomo de análise 3D — {reading_title}

Execute diretamente para reanalisar o CSV desta leitura e regenerar a nuvem de pontos 3D:
    python analisar_leitura.py
    python analisar_leitura.py --show   # abre janela interativa 3D do Matplotlib
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib
import numpy as np

CSV_FILE = Path(__file__).resolve().parent / {csv_filename!r}
OUT_PNG = Path(__file__).resolve().parent / "nuvem_3d_e_perfil.png"
TOLERANCES = {repr(tolerances)}


def load_xyz(path: Path) -> np.ndarray:
    rows = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in s.replace(";", ",").split(",")]
        if len(parts) < 3:
            continue
        try:
            rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
        except ValueError:
            continue
    return np.asarray(rows, dtype=np.float64)


def main() -> None:
    parser = argparse.ArgumentParser(description="Analisa CSV do perfilômetro e gera nuvem 3D.")
    parser.add_argument("--show", action="store_true", help="Exibe janela interativa 3D do Matplotlib.")
    args = parser.parse_args()

    if not args.show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    pts = load_xyz(CSV_FILE)
    xs, ys, zs = pts[:, 0], pts[:, 1], pts[:, 2]
    unique_y = np.unique(np.round(ys, 4))

    widths, heights, areas, tilts = [], [], [], []
    for y_val in unique_y:
        mask = np.isclose(ys, y_val, atol=1e-3)
        sx = xs[mask]
        sz = zs[mask]
        order = np.argsort(sx)
        sx, sz = sx[order], sz[order]

        # Plano Zero automático nas bordas (corrige inclinação da chapa)
        edge_n = max(3, int(0.12 * len(sx)))
        lx, lz = sx[:edge_n], sz[:edge_n]
        rx, rz = sx[-edge_n:], sz[-edge_n:]
        l_idx = np.argsort(lz)[: max(2, edge_n // 2)]
        r_idx = np.argsort(rz)[: max(2, edge_n // 2)]
        xl, zl = float(np.mean(lx[l_idx])), float(np.mean(lz[l_idx]))
        xr, zr = float(np.mean(rx[r_idx])), float(np.mean(rz[r_idx]))
        slope = (zr - zl) / (xr - xl) if abs(xr - xl) > 1e-9 else 0.0
        intercept = zl - slope * xl
        for tol_band in (0.45, 0.25, 0.18):
            res = sz - (slope * sx + intercept)
            inliers = (res >= -tol_band) & (res <= tol_band)
            if int(np.sum(inliers)) >= max(6, int(0.08 * len(sx))):
                slope, intercept = np.polyfit(sx[inliers], sz[inliers], 1)

        cos_t = 1.0 / np.sqrt(1.0 + slope * slope)
        sec_t = np.sqrt(1.0 + slope * slope)
        s_plane = sx * sec_t
        z_rel = np.maximum((sz - (slope * sx + intercept)) * cos_t, 0.0)
        h = float(np.max(z_rel))
        active = s_plane[z_rel >= max(0.15, 0.05 * h)]
        w = float(active[-1] - active[0]) if len(active) >= 2 else 0.0
        a = float(np.trapezoid(z_rel, s_plane)) if hasattr(np, "trapezoid") else float(np.trapz(z_rel, s_plane))
        widths.append(w)
        heights.append(h)
        areas.append(a)
        tilts.append(float(np.degrees(np.arctan(slope))))

    print(f"=== {reading_title} ===")
    print(f"Pontos: {{len(pts)}} | Perfis Y: {{len(unique_y)}} | Plano Zero (tilt X): {{np.mean(tilts):+.2f}}°")
    print(f"Largura média: {{np.mean(widths):.3f}} ± {{np.std(widths):.3f}} mm")
    print(f"Altura média : {{np.mean(heights):.3f}} ± {{np.std(heights):.3f}} mm")
    print(f"Área média   : {{np.mean(areas):.3f}} ± {{np.std(areas):.3f}} mm²")

    fig = plt.figure(figsize=(10, 6), dpi=300)
    ax = fig.add_subplot(111, projection="3d")
    sc = ax.scatter(xs, ys, zs, c=zs, cmap="viridis", s=4, alpha=0.85)
    ax.set_title("Nuvem de Pontos 3D — {reading_title}")
    ax.set_xlabel("X (mm)")
    ax.set_ylabel("Y (mm)")
    ax.set_zlabel("Z (mm)")
    fig.colorbar(sc, ax=ax, shrink=0.65, label="Z (mm)")
    fig.tight_layout()
    fig.savefig(OUT_PNG, dpi=300)
    print(f"Gráfico salvo em: {{OUT_PNG}}")
    if args.show:
        plt.show()
    plt.close(fig)


if __name__ == "__main__":
    main()
'''
    script_path.write_text(code, encoding="utf-8")
    return str(script_path)


def analyze_reading(
    csv_path: Path,
    reading_dir: Path,
    date_display: str,
    reading_number: int,
    tolerances: Optional[Dict[str, Any]] = None,
    previous_summary_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Executa análise completa da leitura e gera gráfico 3D, script Python e relatório Markdown/JSON."""
    tol: Optional[Dict[str, Any]] = dict(tolerances) if isinstance(tolerances, dict) else None

    reading_title = f"{date_display} - Leitura {reading_number}"
    pts = _load_xyz_csv(csv_path)
    if not pts:
        return {"ok": False, "error": f"CSV '{csv_path.name}' sem pontos XYZ válidos para análise."}

    # Agrupa por linha Y (arredondado em 0.001 mm)
    slices: Dict[float, List[Tuple[float, float]]] = {}
    for x, y, z in pts:
        yk = round(y, 3)
        slices.setdefault(yk, []).append((x, z))

    sorted_ys = sorted(slices.keys())
    widths: List[float] = []
    heights: List[float] = []
    areas: List[float] = []
    slice_planes: List[Tuple[float, float, float]] = []
    plane_rmses: List[float] = []
    plane_inliers: List[int] = []

    # Acumulador por coordenada X no plano para perfil transversal médio
    x_bins: Dict[float, List[float]] = {}
    raw_x_bins: Dict[float, List[float]] = {}

    for yk in sorted_ys:
        row = sorted(slices[yk], key=lambda t: t[0])
        xs_row = [t[0] for t in row]
        zs_row = [t[1] for t in row]

        plane = fit_zero_plane_2d(xs_row, zs_row)
        slope = plane["slope"]
        intercept = plane["intercept"]
        cos_t = 1.0 / math.sqrt(1.0 + slope * slope)
        sec_t = math.sqrt(1.0 + slope * slope)

        slice_planes.append((yk, slope, intercept))
        plane_rmses.append(plane["rmse_mm"])
        plane_inliers.append(plane["inlier_count"])

        # Coordenadas no referencial do Plano Zero (s = distância ao longo da placa, z_rel = altura normal à placa)
        s_row = [x * sec_t for x in xs_row]
        z_rel = [max((z - (slope * x + intercept)) * cos_t, 0.0) for x, z in zip(xs_row, zs_row)]

        h = max(z_rel) if z_rel else 0.0
        thresh = max(0.15, 0.05 * h)
        active_s = [s for s, zr in zip(s_row, z_rel) if zr >= thresh]
        w = (active_s[-1] - active_s[0]) if len(active_s) >= 2 else 0.0
        area = 0.0
        for i in range(len(s_row) - 1):
            ds = s_row[i + 1] - s_row[i]
            area += 0.5 * (z_rel[i] + z_rel[i + 1]) * ds

        widths.append(w)
        heights.append(h)
        areas.append(area)
        for s, x, zr, z_raw in zip(s_row, xs_row, z_rel, zs_row):
            x_bins.setdefault(round(s, 3), []).append(zr)
            raw_x_bins.setdefault(round(x, 3), []).append(z_raw)

    zero_plane_summary = _fit_zero_plane_3d(slice_planes)
    zero_plane_summary["rmse_mm"] = round(sum(plane_rmses) / max(len(plane_rmses), 1), 4)
    zero_plane_summary["avg_inliers_per_profile"] = round(sum(plane_inliers) / max(len(plane_inliers), 1), 1)

    w_stats = _stats(widths)
    h_stats = _stats(heights)
    a_stats = _stats(areas)

    # Perfil transversal médio nivelado + perfil bruto médio + linha do Plano Zero
    mean_px = sorted(x_bins.keys())
    mean_pz = [sum(x_bins[x]) / len(x_bins[x]) for x in mean_px]
    std_pz = [
        math.sqrt(sum((v - m) ** 2 for v in x_bins[x]) / max(len(x_bins[x]) - 1, 1))
        for x, m in zip(mean_px, mean_pz)
    ]

    raw_px = sorted(raw_x_bins.keys())
    raw_pz = [sum(raw_x_bins[x]) / len(raw_x_bins[x]) for x in raw_px]
    ax_mid = zero_plane_summary["ax"]
    c_mid = sorted(p[2] for p in slice_planes)[len(slice_planes) // 2] if slice_planes else 0.0
    zero_line_z = [ax_mid * x + c_mid for x in raw_px]

    # Tendência longitudinal (primeiro terço vs último terço do cordão; apenas se houver >= 3 perfis Y)
    trend_thresh = float((tol or {}).get("trend_threshold_pct", DEFAULT_TREND_THRESHOLD_PCT))
    third = max(1, len(sorted_ys) // 3)

    def _longitudinal_trend(series: List[float]) -> Dict[str, Any]:
        if len(series) < 3:
            val = series[0] if series else 0.0
            return {
                "start_mean": round(val, 4),
                "end_mean": round(val, 4),
                "delta": 0.0,
                "delta_pct": 0.0,
                "direction": "PERFIL_2D_UNICO",
            }
        start_avg = sum(series[:third]) / third
        end_avg = sum(series[-third:]) / third
        delta = end_avg - start_avg
        delta_pct = (delta / abs(start_avg) * 100.0) if abs(start_avg) > 1e-9 else 0.0
        return {
            "start_mean": round(start_avg, 4),
            "end_mean": round(end_avg, 4),
            "delta": round(delta, 4),
            "delta_pct": round(delta_pct, 2),
            "direction": _classify_change(delta_pct, trend_thresh),
        }

    trends = {
        "width_mm": _longitudinal_trend(widths),
        "height_mm": _longitudinal_trend(heights),
        "area_mm2": _longitudinal_trend(areas),
    }

    # Verificação de conformidade (somente se houver faixas de tolerância definidas)
    issues: List[str] = []
    if tol is not None and any(k in tol for k in ("width_mm", "height_mm", "area_mm2")):
        w_min, w_max = float(tol["width_mm"][0]), float(tol["width_mm"][1])
        h_min, h_max = float(tol["height_mm"][0]), float(tol["height_mm"][1])
        a_min, a_max = float(tol["area_mm2"][0]), float(tol["area_mm2"][1])
        max_cv = float(tol.get("max_cv_pct", 12.0))

        if w_stats["mean"] < w_min:
            issues.append(f"Largura média ({w_stats['mean']:.2f} mm) ABAIXO do mínimo ({w_min:.2f} mm).")
        elif w_stats["mean"] > w_max:
            issues.append(f"Largura média ({w_stats['mean']:.2f} mm) ACIMA do máximo ({w_max:.2f} mm).")

        if h_stats["mean"] < h_min:
            issues.append(f"Altura média ({h_stats['mean']:.2f} mm) ABAIXO do mínimo ({h_min:.2f} mm).")
        elif h_stats["mean"] > h_max:
            issues.append(f"Altura média ({h_stats['mean']:.2f} mm) ACIMA do máximo ({h_max:.2f} mm).")

        if a_stats["mean"] < a_min:
            issues.append(f"Área média ({a_stats['mean']:.2f} mm²) ABAIXO do mínimo ({a_min:.2f} mm²).")
        elif a_stats["mean"] > a_max:
            issues.append(f"Área média ({a_stats['mean']:.2f} mm²) ACIMA do máximo ({a_max:.2f} mm²).")

        for label_pt, st in [("Largura", w_stats), ("Altura", h_stats), ("Área", a_stats)]:
            if st["cv_pct"] > max_cv:
                issues.append(f"Variabilidade elevada em {label_pt} (CV = {st['cv_pct']:.1f}% > {max_cv:.1f}%).")

        conforme: Optional[bool] = len(issues) == 0
        status_label = "CONFORME" if conforme else "NÃO CONFORME"
    else:
        conforme = None
        status_label = "CARACTERIZAÇÃO EXPLORATÓRIA (SEM FAIXA FIXA)"

    # Comparação com a leitura anterior do mesmo dia (Leitura N-1)
    comparison_prev: Optional[Dict[str, Any]] = None
    if previous_summary_path and previous_summary_path.exists():
        try:
            prev = json.loads(previous_summary_path.read_text(encoding="utf-8"))
            pm = prev.get("metrics") or {}
            comp: Dict[str, Any] = {"previous_reading": prev.get("reading_title", f"Leitura {reading_number - 1}")}
            for key, cur_mean in [
                ("width_mm", w_stats["mean"]),
                ("height_mm", h_stats["mean"]),
                ("area_mm2", a_stats["mean"]),
            ]:
                prev_mean = float((pm.get(key) or {}).get("mean", 0.0))
                delta = cur_mean - prev_mean
                delta_pct = (delta / abs(prev_mean) * 100.0) if abs(prev_mean) > 1e-9 else 0.0
                comp[key] = {
                    "previous_mean": round(prev_mean, 4),
                    "current_mean": round(cur_mean, 4),
                    "delta": round(delta, 4),
                    "delta_pct": round(delta_pct, 2),
                    "direction": _classify_change(delta_pct, trend_thresh),
                }
            comparison_prev = comp
        except Exception:
            comparison_prev = None

    # Gera gráfico 300 DPI + script Python autônomo
    plot_png = reading_dir / "nuvem_3d_e_perfil.png"
    plot_path = _generate_plot(
        pts=pts,
        slice_y=sorted_ys,
        widths=widths,
        heights=heights,
        areas=areas,
        mean_profile_x=mean_px,
        mean_profile_z=mean_pz,
        std_profile_z=std_pz,
        raw_profile_x=raw_px,
        raw_profile_z=raw_pz,
        zero_plane_line_z=zero_line_z,
        output_png=plot_png,
        title=reading_title,
        status_label=status_label,
        tilt_x_deg=zero_plane_summary["tilt_x_deg"],
    )
    script_path = _write_standalone_script(
        script_path=reading_dir / "analisar_leitura.py",
        csv_filename=csv_path.name,
        reading_title=reading_title,
        tolerances=tol,
    )

    summary: Dict[str, Any] = {
        "ok": True,
        "reading_title": reading_title,
        "reading_number": reading_number,
        "folder": str(reading_dir),
        "csv_path": str(csv_path),
        "plot_png_path": plot_path,
        "analysis_script_path": script_path,
        "point_count": len(pts),
        "profile_lines": len(sorted_ys),
        "conforme": conforme,
        "status": status_label,
        "issues": issues,
        "tolerances": tol,
        "metrics": {
            "width_mm": w_stats,
            "height_mm": h_stats,
            "area_mm2": a_stats,
        },
        "longitudinal_trends": trends,
        "zero_plane": zero_plane_summary,
        "comparison_with_previous": comparison_prev,
    }

    summary_json_path = reading_dir / "resumo_analise.json"
    summary_json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # Relatório Markdown concreto para inspeção imediata
    w_tol_str = f"{tol['width_mm'][0]:.2f} – {tol['width_mm'][1]:.2f} mm" if tol and "width_mm" in tol else "Sem referência fixa"
    h_tol_str = f"{tol['height_mm'][0]:.2f} – {tol['height_mm'][1]:.2f} mm" if tol and "height_mm" in tol else "Sem referência fixa"
    a_tol_str = f"{tol['area_mm2'][0]:.2f} – {tol['area_mm2'][1]:.2f} mm²" if tol and "area_mm2" in tol else "Sem referência fixa"

    report_lines = [
        f"# Relatório de Análise — {reading_title}",
        "",
        f"- **Modo / Status:** **{status_label}**",
        f"- **Arquivo CSV:** `{csv_path.name}` ({len(pts)} pontos em {len(sorted_ys)} perfis Y)",
        f"- **Plano Zero Automático:** inclinação X = `{zero_plane_summary['tilt_x_deg']:+.2f}°`, Y = `{zero_plane_summary['tilt_y_deg']:+.2f}°` | RMSE substrato = `{zero_plane_summary['rmse_mm']:.4f} mm`",
        f"- **Script Python da leitura:** `analisar_leitura.py`",
        f"- **Gráfico 3D + Perfil (300 DPI):** `nuvem_3d_e_perfil.png`",
        "",
        "## 1. Resumo Geométrico do Cordão",
        "",
        "| Parâmetro | Média | Desvio Padrão | CV (%) | Mín – Máx | Referência |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
        f"| **Largura (mm)** | {w_stats['mean']:.3f} | ±{w_stats['std']:.3f} | {w_stats['cv_pct']:.1f}% | {w_stats['min']:.2f} – {w_stats['max']:.2f} | {w_tol_str} |",
        f"| **Altura (mm)** | {h_stats['mean']:.3f} | ±{h_stats['std']:.3f} | {h_stats['cv_pct']:.1f}% | {h_stats['min']:.2f} – {h_stats['max']:.2f} | {h_tol_str} |",
        f"| **Área Transversal (mm²)** | {a_stats['mean']:.3f} | ±{a_stats['std']:.3f} | {a_stats['cv_pct']:.1f}% | {a_stats['min']:.2f} – {a_stats['max']:.2f} | {a_tol_str} |",
        "",
        "## 2. Tendência ao Longo do Cordão (Início → Fim em Y)",
        "",
        f"- **Largura:** **{trends['width_mm']['direction']}** ({trends['width_mm']['delta']:+.3f} mm / {trends['width_mm']['delta_pct']:+.1f}%)",
        f"- **Altura:** **{trends['height_mm']['direction']}** ({trends['height_mm']['delta']:+.3f} mm / {trends['height_mm']['delta_pct']:+.1f}%)",
        f"- **Área:** **{trends['area_mm2']['direction']}** ({trends['area_mm2']['delta']:+.3f} mm² / {trends['area_mm2']['delta_pct']:+.1f}%)",
        "",
    ]

    if comparison_prev:
        report_lines.extend([
            f"## 3. Comparação com a Leitura Anterior ({comparison_prev['previous_reading']})",
            "",
            f"- **Largura:** **{comparison_prev['width_mm']['direction']}** ({comparison_prev['width_mm']['delta']:+.3f} mm / {comparison_prev['width_mm']['delta_pct']:+.1f}%)",
            f"- **Altura:** **{comparison_prev['height_mm']['direction']}** ({comparison_prev['height_mm']['delta']:+.3f} mm / {comparison_prev['height_mm']['delta_pct']:+.1f}%)",
            f"- **Área:** **{comparison_prev['area_mm2']['direction']}** ({comparison_prev['area_mm2']['delta']:+.3f} mm² / {comparison_prev['area_mm2']['delta_pct']:+.1f}%)",
            "",
        ])

    report_lines.append("## 4. Diagnóstico e Observações")
    report_lines.append("")
    if conforme is None:
        report_lines.append(
            f"- **Plano Zero automático aplicado:** reta/plano ajustado nas bordas da chapa "
            f"(inclinação X = `{zero_plane_summary['tilt_x_deg']:+.2f}°`, RMSE = `{zero_plane_summary['rmse_mm']:.4f} mm`), "
            "corrigindo eventuais desnivelamentos antes de calcular altura, largura e área."
        )
        if comparison_prev:
            report_lines.append(
                f"- **Variação frente à {comparison_prev['previous_reading']}:** "
                f"Largura `{comparison_prev['width_mm']['direction']}` ({comparison_prev['width_mm']['delta_pct']:+.1f}%), "
                f"Altura `{comparison_prev['height_mm']['direction']}` ({comparison_prev['height_mm']['delta_pct']:+.1f}%), "
                f"Área `{comparison_prev['area_mm2']['direction']}` ({comparison_prev['area_mm2']['delta_pct']:+.1f}%)."
            )
    elif conforme:
        report_lines.append("- Perfil **CONFORME**: largura, altura, área e estabilidade (CV%) dentro das tolerâncias configuradas.")
    else:
        for item in issues:
            report_lines.append(f"- **Alerta:** {item}")

    report_md_path = reading_dir / "relatorio_leitura.md"
    report_md_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    summary["report_md_path"] = str(report_md_path)
    summary["summary_json_path"] = str(summary_json_path)
    return summary
