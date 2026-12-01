"""Exercise the production HTTP routes, including an optional real-browser check."""

import http.client
import http.server
import io
import zipfile
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import tempfile
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from test_tables import workbook

ROOT = Path(__file__).resolve().parents[1]


def list_for_logs(stream):
    for _ in stream:
        pass


class OllamaFixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(503)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/api/chat" or body.get("model") != "fixture" or body["stream"]:
            self.send_error(400)
            return
        if isinstance(body.get("format"), dict):
            catalogue = json.loads(body["messages"][-1]["content"])["catalogue"]
            sheet = next(
                t for t in catalogue if "Sales" in t["column_headers"].values()
            )
            if "choice" in body["format"].get("properties", {}):
                text = json.dumps({"choice": "1"})
            else:
                text = json.dumps(
                    {
                        "steps": [
                            {
                                "source": sheet["source"],
                                "op": "aggregate",
                                "fields": ["Sales"],
                                "function": "AVERAGE",
                            }
                        ]
                    }
                )
        else:
            findings = json.loads(body["messages"][-1]["content"])["executed_results"]
            text = (
                "Calculated the average across the sales records." if findings else ""
            )
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"message": {"content": text}}).encode())


class ChatFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        work = Path(cls.tmp.name)
        for file in (
            "chat_server.py",
            "tabular.py",
            "table_agent.py",
            "software_guides.py",
            "FastChatUI.html",
        ):
            shutil.copy2(ROOT / "Shared" / file, work / file)
        shutil.copytree(ROOT / "Shared/readers", work / "readers")
        if (ROOT / "Shared/vendor").is_dir():
            shutil.copytree(ROOT / "Shared/vendor", work / "vendor")
        engine = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OllamaFixture)
        threading.Thread(target=engine.serve_forever, daemon=True).start()
        cls.addClassCleanup(engine.server_close)
        cls.addClassCleanup(engine.shutdown)
        code = (
            f"import chat_server as s; s.OLLAMA_HOST='http://127.0.0.1:{engine.server_port}';"
            "server=s.ThreadedHTTPServer(('127.0.0.1',0),s.ChatHandler);"
            "print(server.server_port,flush=True); server.serve_forever()"
        )
        cls.proc = subprocess.Popen(
            [sys.executable, "-B", "-c", code],
            cwd=work,
            stdout=subprocess.PIPE,
            text=True,
        )
        cls.addClassCleanup(cls.proc.stdout.close)
        cls.addClassCleanup(cls.proc.wait, 10)
        cls.addClassCleanup(cls.proc.terminate)
        cls.port = int(cls.proc.stdout.readline())
        threading.Thread(
            target=lambda: list_for_logs(cls.proc.stdout), daemon=True
        ).start()
        cls.url = f"http://127.0.0.1:{cls.port}"

    def request(self, path, body=None, **headers):
        try:
            response = urlopen(
                Request(self.url + path, data=body, headers=headers), timeout=5
            )
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, json.load(response)

    def check_model_import(self, suffix, raw, expected):
        status, _, data = self.request("/api/table/import/" + suffix, raw)
        self.assertEqual(status, 200, data)
        tables = [
            {"source": "upload", "file": "Example." + suffix, "sheet": sheet}
            for sheet in data["sheets"]
        ]
        status, _, result = self.request(
            "/api/table/ask",
            json.dumps(
                {
                    "model": "fixture",
                    "question": "What is the mean sales value?",
                    "tables": tables,
                }
            ).encode(),
        )
        self.assertEqual(status, 200, result)
        self.assertIn(expected, result["answer"])
        self.assertIn("Calculated the average", result["answer"])

    def test_tableau_to_model(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as pack:
            pack.writestr("Data/Revenue.csv", "Region,Sales\nSouth,19\nNorth,41\n")
        self.check_model_import("twbx", data.getvalue(), "**30**")

    def test_spss_to_model(self):
        try:
            import pandas as pd
            import pyreadstat
        except ImportError:
            self.skipTest("pyreadstat and pandas required for SAV fixture")
        path = Path(self.tmp.name) / "Input.sav"
        pyreadstat.write_sav(pd.DataFrame({"Sales": [30.0, None, 60.0]}), str(path))
        self.check_model_import("sav", path.read_bytes(), "**45**")

    def test_import_solve_and_bad_file(self):
        status, _, data = self.request("/api/table/import/xlsx", workbook())
        self.assertEqual(status, 200)
        for q, status in [
            ("sum of Sales", 200),
            ("sum of Missing", 422),
            ("=1/0", 422),
        ]:
            result = self.request(
                "/api/table/solve",
                json.dumps({"question": q, "sheet": data["sheets"][0]}).encode(),
            )
            self.assertEqual(result[0], status)
            if status == 200:
                self.assertIn("**50**", result[2]["answer"])
        self.assertEqual(self.request("/api/table/import/xlsx", b"bad")[0], 422)

    def test_oversize_and_save_conflict(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        conn.putrequest("POST", "/api/table/import/xlsx")
        conn.putheader("Content-Length", str(10 * 1024**2 + 1))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()
        revision = self.request("/api/chats")[1]["ETag"]
        self.assertEqual(
            self.request("/api/chats", b"[]", **{"If-Match": revision})[0], 200
        )
        self.assertEqual(
            self.request("/api/chats", b"[]", **{"If-Match": revision})[0], 412
        )

    def test_session_history_and_settings_stay_in_memory(self):
        status, headers, _ = self.request("/api/chats", b'[{"title":"memory-only"}]')
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.request("/api/chats")[2], [{"title": "memory-only"}])
        self.assertEqual(
            self.request("/api/settings", b'{"globalSystemPrompt":"temporary"}')[0], 200
        )
        self.assertEqual(
            self.request("/api/settings")[2]["globalSystemPrompt"], "temporary"
        )
        root = Path(self.tmp.name)
        self.assertFalse((root / "chat_data").exists())
        self.assertFalse((root / "logs").exists())
        self.request("/api/chats", b"[]")
        self.request("/api/settings", b'{"globalSystemPrompt":""}')

    def test_foreign_origin_and_host_rejected(self):
        self.assertEqual(
            self.request("/api/chats", b"[]", Origin="https://example.org")[0], 403
        )
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            conn.request("GET", "/api/chats", headers={"Host": "elsewhere.example"})
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()

    def test_offline_browser_followup_after_reload(self):
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError:
            self.skipTest("Playwright unavailable")
        with sync_playwright() as pw:
            exe = os.environ.get("TABLE_TEST_CHROMIUM") or pw.chromium.executable_path
            if not Path(exe).is_file():
                self.skipTest(
                    "Chromium unavailable (set TABLE_TEST_CHROMIUM to an executable)"
                )
            browser = pw.chromium.launch(
                executable_path=exe, args=["--disable-dev-shm-usage", "--no-sandbox"]
            )
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(self.url)
                page.wait_for_function(
                    "document.querySelector('#model-name').textContent === 'Engine Offline'"
                )
                page.locator("#f-inp").set_input_files(
                    {
                        "name": "Book.xlsx",
                        "mimeType": "application/octet-stream",
                        "buffer": workbook(),
                    }
                )
                expect(page.locator("#table-controls")).to_be_visible()
                page.locator("#table-sheet").select_option("0")
                page.locator("#msg-inp").fill("average of Sales")
                page.locator("#send-btn").click()
                expect(page.locator("#msgs")).to_contain_text("AVERAGE(C3:C4)")
                page.wait_for_function(
                    "getConv()?.msgs.at(-1)?.content.includes('**25**')"
                )
                import time

                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    saved = self.request("/api/chats")[2]
                    if saved and len(saved[0]["msgs"]) == 2:
                        break
                    time.sleep(0.05)
                else:
                    self.fail("Calculation history was not saved")
                page.reload()
                expect(page.locator("#table-controls")).to_be_visible()
                page.locator("#table-sheet").select_option("0")
                page.locator("#msg-inp").fill("=SUMPRODUCT(A3:A4,B3:B4)")
                page.locator("#send-btn").click()
                page.wait_for_function(
                    "getConv()?.msgs.at(-1)?.content.includes('**50**')"
                )
                page.locator("#msg-inp").fill("sum of Missing")
                page.locator("#send-btn").click()
                expect(page.locator("#toasts")).to_contain_text("Expected one column")
                expect(page.locator("#msg-inp")).to_have_value("sum of Missing")
                self.assertEqual(errors, [])
            finally:
                browser.close()
