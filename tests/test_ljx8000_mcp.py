"""Testes automatizados end-to-end para o servidor MCP Keyence LJ-X8000."""
from __future__ import annotations

import ftplib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analyzer import analyze_reading, fit_zero_plane_2d
from auto_watcher import LJX8000AutoWatcher, _parse_ftp_list_sizes
from bridge_server import LJX8000ControllerService, load_config
from ftp_receiver import LightweightFTPReceiver, convert_keyence_csv_to_xyz_artifacts
from mcp_server import handle_rpc
from protocol import format_command, parse_response, validate_parameter_updates


class TestLJX8000Protocol(unittest.TestCase):
    def test_format_and_parse_ok_and_error(self) -> None:
        self.assertEqual(format_command("PR"), b"PR\r\n")
        ok = parse_response("M0,+006.42,+002.85,+013.91\r\n")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["command"], "M0")
        self.assertEqual(len(ok["fields"]), 3)

        err = parse_response("ER,PW,22\r\n")
        self.assertFalse(err["ok"])
        self.assertEqual(err["error_code"], "22")
        self.assertIn("PW", err["error"])

    def test_validate_parameters(self) -> None:
        norm, errs = validate_parameter_updates(
            {"program_number": 3, "exposure_us": 320, "trigger_mode": "encoder"}
        )
        self.assertEqual(errs, [])
        self.assertEqual(norm["program_number"], 3)
        self.assertEqual(norm["trigger_mode"], "encoder")

        _, errs_bad = validate_parameter_updates({"program_number": 1000, "laser_power_pct": 250})
        self.assertEqual(len(errs_bad), 2)


class TestLJX8000ServiceAndMCP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        cfg = load_config(None)
        cfg.update(
            {
                "mode": "sim",
                "ftp_enabled": False,
                "scans_dir": str(base / "scans"),
                "ftp_inbox_dir": str(base / "ftp_inbox"),
                "audit_log_path": str(base / "logs" / "audit.jsonl"),
            }
        )
        self.service = LJX8000ControllerService(cfg, force_sim=True)

    def tearDown(self) -> None:
        self.service.stop_ftp()
        self.tmp.cleanup()

    def test_parameter_safety_dry_run_and_confirmation(self) -> None:
        # 1. dry_run=True não altera o valor real
        preview = self.service.set_parameters({"exposure_us": 500.0}, dry_run=True)
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(self.service.get_parameters()["parameters"]["exposure_us"], 240.0)

        # 2. dry_run=False sem operator_confirmed=True deve bloquear
        blocked = self.service.set_parameters(
            {"exposure_us": 500.0}, dry_run=False, operator_confirmed=False
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(self.service.get_parameters()["parameters"]["exposure_us"], 240.0)

        # 3. dry_run=False + operator_confirmed=True aplica e grava auditoria
        applied = self.service.set_parameters(
            {"exposure_us": 500.0, "program_number": 2}, dry_run=False, operator_confirmed=True
        )
        self.assertTrue(applied["ok"])
        self.assertEqual(self.service.get_parameters()["parameters"]["exposure_us"], 500.0)
        self.assertEqual(self.service.get_parameters()["parameters"]["program_number"], 2)
        self.assertTrue(self.service.audit_log_path.exists())

    def test_mcp_rpc_full_workflow(self) -> None:
        init_resp = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, service=self.service)
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "keyence-ljx8000")

        list_resp = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, service=self.service)
        assert list_resp is not None
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertIn("ljx_download_pointcloud", tool_names)
        self.assertIn("ljx_set_parameters", tool_names)

        trig = handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ljx_trigger_scan", "arguments": {"action": "single"}},
            },
            service=self.service,
        )
        assert trig is not None
        self.assertFalse(trig["result"]["isError"])

        pc = handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "ljx_download_pointcloud", "arguments": {"label": "teste_pu40"}},
            },
            service=self.service,
        )
        assert pc is not None
        self.assertFalse(pc["result"]["isError"])
        payload = json.loads(pc["result"]["content"][0]["text"])
        self.assertEqual(payload["reading_number"], 1)
        self.assertTrue(Path(payload["reading_folder"]).name.endswith(" - Leitura 1"))
        self.assertTrue(Path(payload["csv_path"]).exists())
        self.assertGreater(payload["point_count"], 1000)

        analysis = payload["analysis"]
        self.assertTrue(analysis["ok"])
        self.assertIn(analysis["status"], {"CONFORME", "NÃO CONFORME", "CARACTERIZAÇÃO EXPLORATÓRIA (SEM FAIXA FIXA)"})
        self.assertTrue(Path(analysis["report_md_path"]).exists())
        self.assertTrue(Path(analysis["analysis_script_path"]).exists())
        self.assertTrue(Path(analysis["plot_png_path"]).exists())

        # Segunda leitura no mesmo dia deve criar 'Leitura 2' e comparar com 'Leitura 1'
        handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ljx_trigger_scan", "arguments": {"action": "single"}},
            },
            service=self.service,
        )
        pc2 = handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "ljx_download_pointcloud", "arguments": {"label": "teste_pu40"}},
            },
            service=self.service,
        )
        assert pc2 is not None
        payload2 = json.loads(pc2["result"]["content"][0]["text"])
        self.assertEqual(payload2["reading_number"], 2)
        self.assertTrue(Path(payload2["reading_folder"]).name.endswith(" - Leitura 2"))
        comp = payload2["analysis"]["comparison_with_previous"]
        self.assertIsNotNone(comp)
        self.assertIn("width_mm", comp)
        self.assertIn("direction", comp["width_mm"])

    def test_ftp_receiver_and_heightmap_conversion(self) -> None:
        base = Path(self.tmp.name)
        inbox = base / "ftp_test_inbox"
        out = base / "ftp_test_out"
        ftp_srv = LightweightFTPReceiver(inbox_dir=inbox, host="127.0.0.1", port=0, username="keyence", password="ljx8000")
        ftp_srv.start()
        try:
            sample_csv = b"0.0,1.2,2.5,1.2,0.0\n0.0,1.3,2.6,1.3,0.0\n"
            with ftplib.FTP() as client:
                client.connect("127.0.0.1", ftp_srv.port, timeout=5)
                client.login("keyence", "ljx8000")
                client.set_pasv(True)
                client.storbinary("STOR batch_001.csv", io.BytesIO(sample_csv))
            received = inbox / "batch_001.csv"
            self.assertTrue(received.exists())

            conv = convert_keyence_csv_to_xyz_artifacts(received, out, label="ftp_bead", save_npy=False)
            self.assertTrue(conv["ok"])
            self.assertEqual(conv["point_count"], 10)
            self.assertAlmostEqual(conv["bounds_mm"]["z_max"], 2.6, places=4)

            # Testa formato real 1-coluna (perfil único 2D do LJ-X8060)
            single_col = inbox / "single_profile.csv"
            single_col.write_text("-2.5\n-1.0\n0.5\n-1.0\n-2.5\n", encoding="utf-8")
            conv_1d = convert_keyence_csv_to_xyz_artifacts(single_col, out, label="1d_real", save_npy=False)
            self.assertTrue(conv_1d["ok"])
            self.assertEqual(conv_1d["point_count"], 5)
            self.assertEqual(conv_1d["bounds_mm"]["y_min"], 0.0)
            self.assertEqual(conv_1d["bounds_mm"]["y_max"], 0.0)
        finally:
            ftp_srv.stop()

    def test_zero_plane_tilt_correction(self) -> None:
        import math

        # Simula placa inclinada a 15 graus com cordão retangular/parabólico de altura normal 3.0 mm
        tilt_deg = 15.0
        slope = math.tan(math.radians(tilt_deg))
        intercept = -1.2
        xs = [-8.0 + 0.1 * i for i in range(161)]
        cos_t = math.cos(math.radians(tilt_deg))
        zs = []
        for x in xs:
            z_plane = slope * x + intercept
            s = x / cos_t
            bead_h = 3.0 * (1.0 - (s / 3.0) ** 2) if abs(s) <= 3.0 else 0.0
            zs.append(z_plane + bead_h / cos_t)

        plane = fit_zero_plane_2d(xs, zs)
        self.assertAlmostEqual(plane["tilt_deg"], tilt_deg, delta=0.5)
        self.assertLess(plane["rmse_mm"], 0.05)

        base = Path(self.tmp.name)
        rdir = base / "tilt_test"
        rdir.mkdir(parents=True, exist_ok=True)
        csv_p = rdir / "tilted.csv"
        csv_p.write_text(
            "x_mm,y_mm,z_mm\n" + "\n".join(f"{x:.4f},0.0,{z:.4f}" for x, z in zip(xs, zs)) + "\n",
            encoding="utf-8",
        )
        res = analyze_reading(csv_p, rdir, "04/12/26", 1, tolerances=None)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["conforme"])
        self.assertAlmostEqual(res["zero_plane"]["tilt_x_deg"], tilt_deg, delta=0.5)
        self.assertAlmostEqual(res["metrics"]["height_mm"]["mean"], 3.0, delta=0.15)
        self.assertAlmostEqual(res["metrics"]["width_mm"]["mean"], 6.0, delta=0.35)
        # Garante que o script standalone gerado compila em Python (ex.: None em vez de null)
        compile(Path(res["analysis_script_path"]).read_text(encoding="utf-8"), res["analysis_script_path"], "exec")

    def test_auto_watcher_list_parser_and_baseline(self) -> None:
        sizes = _parse_ftp_list_sizes([
            "-r--r--r-- 0 root root 28800 Dec  4 23:23 261204_232309_profile.csv",
            "drwxr-xr-x 0 root root     0 Dec  4 23:00 .",
        ])
        self.assertEqual(sizes["261204_232309_profile.csv"], 28800)
        self.assertNotIn(".", sizes)

        base = Path(self.tmp.name)
        cfg = load_config(None)
        cfg.update({
            "scans_dir": str(base / "w_scans"),
            "ftp_inbox_dir": str(base / "w_inbox"),
            "audit_log_path": str(base / "w_logs" / "audit.jsonl"),
        })
        watcher = LJX8000AutoWatcher(cfg, state_path=base / "w_state.json", poll_interval_s=0.1, stability_wait_s=0.0)
        self.assertFalse(watcher._initialized)
        watcher._initialized = True
        watcher.seen_files.add("/SD2/lj-x3d/savedata/old.csv")
        watcher._save_state()

        watcher2 = LJX8000AutoWatcher(cfg, state_path=base / "w_state.json", poll_interval_s=0.1, stability_wait_s=0.0)
        self.assertTrue(watcher2._initialized)
        self.assertIn("/SD2/lj-x3d/savedata/old.csv", watcher2.seen_files)

    def test_ftp_push_auto_analyze_on_stor(self) -> None:
        import time

        base = Path(self.tmp.name)
        cfg = load_config(None)
        cfg.update(
            {
                "mode": "sim",
                "ftp_enabled": True,
                "auto_analyze_ftp_push": True,
                "ftp_host": "127.0.0.1",
                "ftp_port": 0,
                "scans_dir": str(base / "push_scans"),
                "ftp_inbox_dir": str(base / "push_inbox"),
                "audit_log_path": str(base / "push_logs" / "audit.jsonl"),
                "tolerances": None,
            }
        )
        svc = LJX8000ControllerService(cfg, force_sim=True)
        svc.start_ftp_if_enabled()
        assert svc.ftp_receiver is not None
        try:
            # Simula perfil 2D enviado pelo LJ-X8000 via FTP Push
            profile_csv = "\n".join(
                ["-2.0"] * 10 + ["0.0", "1.5", "3.0", "1.5", "0.0"] + ["-2.0"] * 10
            ).encode("utf-8")
            with ftplib.FTP() as client:
                client.connect("127.0.0.1", svc.ftp_receiver.port, timeout=5)
                client.login("keyence", "ljx8000")
                client.set_pasv(True)
                client.storbinary("STOR push_test.csv", io.BytesIO(profile_csv))

            # Aguarda a thread de análise automática concluir
            deadline = time.time() + 10.0
            created = []
            while time.time() < deadline:
                scans_root = base / "push_scans"
                if scans_root.exists():
                    created = [p for p in scans_root.iterdir() if p.is_dir() and (p / "relatorio_leitura.md").exists()]
                    if created:
                        break
                time.sleep(0.1)

            self.assertEqual(len(created), 1)
            rdir = created[0]
            self.assertTrue(rdir.name.endswith(" - Leitura 1"))
            self.assertTrue((rdir / "analisar_leitura.py").exists())
            self.assertTrue((rdir / "nuvem_3d_e_perfil.png").exists())
            self.assertTrue((rdir / "resumo_analise.json").exists())

            # Testa APPE (append em arquivo de resultado /result/*.txt) sem gerar pasta de nuvem 3D
            with ftplib.FTP() as client:
                client.connect("127.0.0.1", svc.ftp_receiver.port, timeout=5)
                client.login("keyence", "ljx8000")
                client.set_pasv(True)
                client.cwd("/lj-x3d/result/SD1_033")
                client.storbinary("STOR res.txt", io.BytesIO(b"1.0,2.0,3.0\n"))
                client.storbinary("APPE res.txt", io.BytesIO(b"1.1,2.1,3.1\n"))
            res_txt = (base / "push_inbox" / "res.txt").read_text(encoding="utf-8")
            self.assertIn("1.0,2.0,3.0", res_txt)
            self.assertIn("1.1,2.1,3.1", res_txt)
            # Nenhuma nova pasta de leitura deve ter sido criada por /result/res.txt
            all_dirs = [p for p in (base / "push_scans").iterdir() if p.is_dir()]
            self.assertEqual(len(all_dirs), 1)
        finally:
            svc.stop_ftp()

    def test_convert_keyence_height_png_15bit(self) -> None:
        import cv2
        import numpy as np
        from ftp_receiver import convert_keyence_height_png_to_xyz_artifacts

        base = Path(self.tmp.name)
        png_p = base / "test_IMG_HEIGHT_OK.png"
        # Cria matriz 40x80: fundo no plano z=0 (16384 ~ 0.0 mm) + cordão de +3.0 mm no centro
        mat = np.full((40, 80), 16384, dtype=np.uint16)
        delta_3mm = int(round((3.0 / 14.6) * 32767.0))
        mat[:, 30:50] = 16384 + delta_3mm
        cv2.imwrite(str(png_p), mat)

        out_dir = base / "png_out"
        conv = convert_keyence_height_png_to_xyz_artifacts(png_p, out_dir, label="png3d", save_npy=False)
        self.assertTrue(conv["ok"])
        self.assertEqual(conv["point_count"], 40 * 80)
        res = analyze_reading(Path(conv["csv_path"]), out_dir, "04/12/26", 1, tolerances=None)
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(res["metrics"]["height_mm"]["mean"], 3.0, delta=0.05)

    def test_ftp_push_stitch_multiple_blocks_into_single_folder_and_csv(self) -> None:
        import time
        import cv2
        import numpy as np

        base = Path(self.tmp.name)
        cfg = load_config(None)
        cfg.update(
            {
                "mode": "sim",
                "ftp_enabled": True,
                "auto_analyze_ftp_push": True,
                "stitch_ftp_sessions": True,
                "session_idle_timeout_s": 5.0,
                "ftp_host": "127.0.0.1",
                "ftp_port": 0,
                "scans_dir": str(base / "stitch_scans"),
                "ftp_inbox_dir": str(base / "stitch_inbox"),
                "audit_log_path": str(base / "stitch_logs" / "audit.jsonl"),
                "tolerances": None,
            }
        )
        svc = LJX8000ControllerService(cfg, force_sim=True)
        svc.start_ftp_if_enabled()
        assert svc.ftp_receiver is not None
        try:
            mat = np.full((20, 60), 16384, dtype=np.uint16)
            delta_3mm = int(round((3.0 / 14.6) * 32767.0))
            mat[:, 20:40] = 16384 + delta_3mm
            ok_enc, buf = cv2.imencode(".png", mat)
            self.assertTrue(ok_enc)
            png_bytes = buf.tobytes()

            with ftplib.FTP() as client:
                client.connect("127.0.0.1", svc.ftp_receiver.port, timeout=5)
                client.login("keyence", "ljx8000")
                client.set_pasv(True)
                client.cwd("/lj-x3d/image/SD1_033/session1")
                for idx in range(1, 4):
                    client.storbinary(f"STOR blk_{idx:03d}_IMG_HEIGHT_OK.png", io.BytesIO(png_bytes))
                client.quit()

            deadline = time.time() + 10.0
            finished = []
            while time.time() < deadline:
                scans_root = base / "stitch_scans"
                if scans_root.exists():
                    finished = [p for p in scans_root.iterdir() if p.is_dir() and (p / "relatorio_leitura.md").exists()]
                    if finished:
                        break
                time.sleep(0.1)

            self.assertEqual(len(finished), 1)
            rdir = finished[0]
            self.assertTrue(rdir.name.endswith(" - Leitura 1"))
            csv_files = list(rdir.glob("*.csv"))
            self.assertEqual(len(csv_files), 1)
            summary = json.loads((rdir / "resumo_analise.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["point_count"], 3 * 20 * 60)
            self.assertEqual(summary["profile_lines"], 3 * 20)
            self.assertAlmostEqual(summary["metrics"]["height_mm"]["mean"], 3.0, delta=0.05)
        finally:
            svc.stop_ftp()


if __name__ == "__main__":
    unittest.main()
