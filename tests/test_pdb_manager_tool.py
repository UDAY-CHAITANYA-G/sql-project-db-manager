"""Unit tests for ProjectDBTools/PDBManagerTool/pdb_manager_tool.py."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

WEB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web"))
sys.path.insert(0, WEB_DIR)
import pdb_manager_tool as db_monitor  # noqa: E402


class TestDbMonitor(unittest.TestCase):
    def test_http_endpoints_serve_ui_config_projects_and_pdb_audit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rep_path = os.path.join(tmpdir, "report.json")
            log_path = os.path.join(tmpdir, "audit.log")
            server = ThreadingHTTPServer(("127.0.0.1", 0), db_monitor.make_handler(rep_path, log_path))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("PDB Manager Tool", html)
                    self.assertIn("Environment & Config", html)
                    self.assertIn("Migration & Release Audit", html)
                    self.assertIn("Code Review Check", html)
                    self.assertNotIn("id: 'db-cleaner'", html)
                    self.assertNotIn("id: 'maintenance'", html)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tools/jobs") as resp:
                    jobs_res = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("jobs", jobs_res)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config") as resp:
                    cfg_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(cfg_res["ok"])
                    self.assertIn("sql_server", cfg_res["config"])

                with patch.object(db_monitor, "get_projects", return_value=[{"name": "ProjA", "catalog": "DIT_ProjA", "conn": ""}]):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tools/projects?env=DIT") as resp:
                        p_res = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(p_res["connected"])
                        self.assertEqual(p_res["projects"][0]["catalog"], "DIT_ProjA")

                mock_pdb_list = [{"name": "ProjA", "catalog": "DIT_ProjA", "online": True, "migration_count": 3, "failed_migrations": 0, "release_count": 1, "failed_releases": 0}]
                mock_pdb_detail = {
                    "project": {"name": "ProjA", "catalog": "DIT_ProjA"},
                    "migrations": [{"name": "V20261215__Init.sql", "status": "Success", "applied_on": "2026-12-15T06:00:00", "script_details": "Init", "changed_by": "test-user", "changed_on": "2026-12-15T05:55:00", "error_message": '[{"status":"Success","dateUtc":"2026-12-15T06:00:00Z","error":null}]'}],
                    "releases": [{"name": "R_01.sql", "status": "Success", "applied_on": "2026-12-15T06:05:00", "script_details": "Rel", "changed_by": "test-user", "changed_on": "2026-12-15T06:01:00", "error_message": ""}],
                }
                with patch.object(db_monitor, "fetch_pdb_audit_list", return_value=mock_pdb_list), \
                     patch.object(db_monitor, "fetch_pdb_audit_detail", return_value=mock_pdb_detail):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pdb-audit") as resp:
                        pa_res = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(pa_res["connected"])
                        self.assertEqual(pa_res["projects"][0]["migration_count"], 3)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pdb-audit?db=DIT_ProjA") as resp:
                        pd_res = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(pd_res["connected"])
                        self.assertEqual(pd_res["migrations"][0]["changed_by"], "test-user")
                        self.assertEqual(pd_res["releases"][0]["name"], "R_01.sql")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
