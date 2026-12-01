"""Opt-in browser-to-model regression. Set TABLE_TEST_ENGINE_URL, TABLE_TEST_ENGINE
(ollama or llama.cpp), TABLE_TEST_MODEL and optionally TABLE_TEST_ENGINE_KEY and TABLE_TEST_CHROMIUM."""

import io
import zipfile
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import threading
import shutil
import unittest
from test_chat_flow import ROOT, list_for_logs
from test_tables import workbook


class LiveModel(unittest.TestCase):
    def test_automatic_workbook_question(self):
        engine = os.environ.get("TABLE_TEST_ENGINE_URL")
        model = os.environ.get("TABLE_TEST_MODEL")
        if not engine or not model:
            self.skipTest("Live model endpoint and model ID not configured")
        from playwright.sync_api import sync_playwright, expect

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            for f in (
                "chat_server.py",
                "tabular.py",
                "table_agent.py",
                "software_guides.py",
                "FastChatUI.html",
            ):
                shutil.copy2(ROOT / "Shared" / f, work / f)
            shutil.copytree(ROOT / "Shared/readers", work / "readers")
            if (ROOT / "Shared/vendor").is_dir():
                shutil.copytree(ROOT / "Shared/vendor", work / "vendor")
            code = (
                "import chat_server as s,os; "
                "s.LLAMA_CPP_MODE=os.environ.get('TABLE_TEST_ENGINE')=='llama.cpp'; "
                "s.OLLAMA_HOST=os.environ['TABLE_TEST_ENGINE_URL']; "
                "s.ENGINE_KEY=os.environ.get('TABLE_TEST_ENGINE_KEY',''); "
                "server=s.ThreadedHTTPServer(('127.0.0.1',0),s.ChatHandler); "
                "print(server.server_port,flush=True);server.serve_forever()"
            )
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", code],
                cwd=work,
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                port = int(proc.stdout.readline())
                threading.Thread(
                    target=list_for_logs, args=(proc.stdout,), daemon=True
                ).start()
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(
                        executable_path=os.environ.get("TABLE_TEST_CHROMIUM")
                        or pw.chromium.executable_path,
                        args=["--no-sandbox", "--disable-dev-shm-usage"],
                    )
                    try:
                        page = browser.new_page()
                        page.goto(f"http://127.0.0.1:{port}")
                        page.wait_for_function("S.engineReady")
                        page.evaluate("model => applyModel(model)", model)
                        for platform, question, expected in [
                            (
                                "spss",
                                "Predict Sales from Spend using linear regression",
                                "Move Sales to Dependent",
                            ),
                            (
                                "tableau",
                                "Show average Sales by Region",
                                "Region to Rows",
                            ),
                        ]:
                            with self.subTest(platform=platform):
                                page.locator("#nc-btn").click()
                                page.locator("#guide-platform").select_option(platform)
                                page.locator("#guide-columns").fill(
                                    "Sales\nSpend\nRegion"
                                )
                                page.locator("#msg-inp").fill(question)
                                with page.expect_response(
                                    lambda r: r.url.endswith("/api/table/guide"),
                                    timeout=300000,
                                ) as reply:
                                    page.locator("#send-btn").click()
                                self.assertEqual(
                                    reply.value.status, 200, reply.value.text()
                                )
                                expect(page.locator("#msgs")).to_contain_text(expected)
                                expect(page.locator("#msgs")).to_contain_text(
                                    "Only column titles"
                                )
                        page.locator("#guide-platform").select_option("")
                        package = io.BytesIO()
                        with zipfile.ZipFile(package, "w") as z:
                            z.writestr(
                                "Data/Revenue.csv",
                                "Region,Revenue\nA,3\nB,6\nC,9\nD,14\n",
                            )
                        cases = [
                            (
                                "Sales.xlsx",
                                workbook(),
                                "What is the average of Sales in FY 26?",
                                "AVERAGE(C3:C4)",
                                "25",
                            ),
                            (
                                "Report.twbx",
                                package.getvalue(),
                                "What is the sum of Revenue?",
                                "SUM(B2:B5)",
                                "32",
                            ),
                        ]
                        try:
                            import pandas as pd
                            import pyreadstat
                        except ImportError:
                            pass  # The separate native SPSS test reports this optional dependency.
                        else:
                            sav = work / "Research.sav"
                            pyreadstat.write_sav(
                                pd.DataFrame({"Score": [41.0, None, 59.0]}), str(sav)
                            )
                            cases.append(
                                (
                                    sav.name,
                                    sav.read_bytes(),
                                    "Find the mean of Score",
                                    "AVERAGE(A2:A4)",
                                    "50",
                                )
                            )
                        for name, raw, question, formula, value in cases:
                            with self.subTest(file=name):
                                page.locator("#nc-btn").click()
                                page.locator("#f-inp").set_input_files(
                                    {
                                        "name": name,
                                        "mimeType": "application/octet-stream",
                                        "buffer": raw,
                                    }
                                )
                                expect(page.locator("#table-sheet")).to_have_value(
                                    "auto"
                                )
                                page.locator("#msg-inp").fill(question)
                                with page.expect_response(
                                    lambda r: r.url.endswith("/api/table/ask"),
                                    timeout=300000,
                                ) as finished:
                                    page.locator("#send-btn").click()
                                r = finished.value
                                self.assertEqual(r.status, 200, r.text())
                                answer = r.json()["answer"]
                                self.assertIn("**" + value + "**", answer, answer)
                                self.assertIn(formula, answer, answer)
                                self.assertIn("Model interpretation", answer, answer)
                                self.assertNotIn(
                                    "could not return an interpretation", answer
                                )
                                expect(page.locator("#msgs")).to_contain_text(formula)
                    finally:
                        browser.close()
            finally:
                proc.terminate()
                proc.wait(10)
                proc.stdout.close()
