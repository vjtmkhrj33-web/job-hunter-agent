import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
import io
from http.server import HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import server
from test_engine_core import make_isolated_engine, SAMPLE_FINTECH_JD


class TestServerAPIAndUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls._tmp.name)
        cls.orig_engine = server.engine
        server.engine = make_isolated_engine(cls.tmp_path)
        cls.httpd = HTTPServer(("127.0.0.1", 0), server.JobAgentHTTPHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server.engine = cls.orig_engine
        cls._tmp.cleanup()

    _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get(self, path: str):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, method="GET")
        with self._opener.open(req, timeout=10) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()

    def _post(self, path: str, payload: dict):
        url = f"http://127.0.0.1:{self.port}{path}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._opener.open(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_get_ui_root(self):
        status, ctype, raw = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"<html", raw.lower())

    def test_get_all_read_endpoints(self):
        endpoints = [
            "/api/stats",
            "/api/tracker",
            "/api/shortlist",
            "/api/watchlist",
            "/api/scrape/seen",
            "/api/skills/status",
            "/api/references",
            "/api/integrations",
            "/api/integrations/config",
            "/api/variants",
            "/api/profile",
            "/api/profile/master_cv",
            "/api/prep/brief?company=Razorpay&role=SPM",
            "/api/prep/deepdive?company=Razorpay&role=SPM",
            "/api/interview/screening_questions",
            "/api/interview/triple_a?company=Razorpay&role=SPM",
            "/api/interview/follow_up_draft?company=Razorpay&role=SPM",
            "/api/applications",
            "/api/applications/history",
        ]
        for ep in endpoints:
            with self.subTest(endpoint=ep):
                status, ctype, raw = self._get(ep)
                self.assertEqual(status, 200)
                self.assertIn("application/json", ctype)
                data = json.loads(raw.decode("utf-8"))
                self.assertIsNotNone(data)

    def test_backup_export_returns_valid_zip(self):
        status, ctype, raw = self._get("/api/backup/export")
        self.assertEqual(status, 200)
        self.assertIn("application/zip", ctype)
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = zf.namelist()
            self.assertIn("tracker.csv", names)

    def test_path_traversal_blocked(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/download/../../Windows/win.ini")
        self.assertIn(ctx.exception.code, (403, 404))

        status, _, raw = self._get("/api/applications/file?slug=..&name=server.py")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertFalse(data.get("ok"))

    def test_post_endpoints(self):
        st, res = self._post("/api/jobs/score", {
            "company": "Razorpay",
            "role": "Senior Product Manager",
            "jd_text": SAMPLE_FINTECH_JD,
            "location": "Bengaluru",
        })
        self.assertEqual(st, 200)
        self.assertIn("score", res)

        st, res = self._post("/api/jobs/scrutinize", {"company": "Razorpay"})
        self.assertEqual(st, 200)
        self.assertFalse(res.get("ok"))

        st, res = self._post("/api/jobs/scrutinize", {
            "company": "Razorpay",
            "role": "Senior Product Manager",
            "jd_text": SAMPLE_FINTECH_JD,
            "location": "Bengaluru",
        })
        self.assertEqual(st, 200)
        self.assertTrue(res.get("ok"))

        st, res = self._post("/api/prep/mock", {
            "question": "Tell me about a product failure.",
            "answer": "I shipped a feature without metrics and learned to instrument funnels first.",
        })
        self.assertEqual(st, 200)

        st, res = self._post("/api/followup", {"company": "Razorpay", "role": "Senior PM"})
        self.assertEqual(st, 200)

        st, res = self._post("/api/interview/gap_analysis", {
            "company": "Razorpay", "role": "Senior PM", "jd_text": SAMPLE_FINTECH_JD
        })
        self.assertEqual(st, 200)

        st, res = self._post("/api/interview/company_research", {
            "company": "Razorpay", "question": "What are their key products?"
        })
        self.assertEqual(st, 200)

        st, res = self._post("/api/interview/star_draft", {
            "question": "Describe a difficult stakeholder alignment."
        })
        self.assertEqual(st, 200)

        st, res = self._post("/api/upskill/run", {
            "mode": "jd", "target_input": SAMPLE_FINTECH_JD, "company": "Razorpay", "role": "Senior PM"
        })
        self.assertEqual(st, 200)

        st, res = self._post("/api/scanner/toggle", {})
        self.assertEqual(st, 200)
        self.assertIn("scanner_active", res)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/api/nonexistent_endpoint", {})
        self.assertEqual(ctx.exception.code, 404)

    def test_ui_api_contract_and_js_syntax(self):
        ui_html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        server_py = (ROOT / "server.py").read_text(encoding="utf-8")

        ui_apis = set(re.findall(r"/api/[a-zA-Z0-9_/]+", ui_html))
        missing = [ep for ep in sorted(ui_apis) if ep not in server_py]
        self.assertEqual(missing, [], f"UI calls API endpoints not found in server.py: {missing}")

        # Validate inline <script> syntax using node --check
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", ui_html, re.DOTALL | re.IGNORECASE)
        self.assertTrue(len(scripts) >= 1, "Expected at least one inline <script> block in ui/index.html")
        for idx, js in enumerate(scripts):
            js_file = self.tmp_path / f"ui_script_{idx}.js"
            js_file.write_text(js, encoding="utf-8")
            proc = subprocess.run(
                ["node", "--check", str(js_file)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"JS syntax error in ui/index.html script #{idx}:\n{proc.stderr}")

        # Check for duplicate HTML element IDs
        ids = re.findall(r'\bid=["\']([^"\']+)["\']', ui_html)
        dups = sorted({x for x in ids if ids.count(x) > 1})
        self.assertEqual(dups, [], f"Duplicate HTML element IDs in ui/index.html: {dups}")


if __name__ == "__main__":
    unittest.main()
