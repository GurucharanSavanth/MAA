import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Windows"))
import runtime
from software_guides import guide


def ask_for(method, fields):
    return Mock(return_value=json.dumps({"method": method, "fields": fields}))


class SoftwareGuides(unittest.TestCase):
    def test_spss_multiple_regression_roles_and_no_fabricated_estimates(self):
        request = {
            "platform": "spss",
            "question": "Predict Sales from Price and Spend",
            "columns": ["Sales", "Price", "Spend"],
        }
        answer = guide(request, ask_for("linear", request["columns"]))
        self.assertIn(
            "Move Sales to Dependent. Move Price, Spend to Independent(s)", answer
        )
        self.assertIn("Only column titles", answer)
        self.assertNotIn("Check against", answer)

    def test_explicit_columns_cannot_be_silently_ignored(self):
        request = {
            "platform": "spss",
            "question": "Predict Sales from Spend and Price",
            "columns": ["Sales", "Spend", "Price"],
        }
        self.assertIn(
            "role of Price", guide(request, ask_for("linear", ["Sales", "Spend"]))
        )
        with self.assertRaises(ValueError):
            guide(request, ask_for("linear", ["Sales", "Revenue"]))

    def test_invalid_or_duplicate_header(self):
        for cols in (["Sales", "sales"], [], [7], ["x" * 161]):
            with self.subTest(cols=cols), self.assertRaises(ValueError):
                guide(
                    {
                        "platform": "tableau",
                        "question": "Average sales",
                        "columns": cols,
                    },
                    ask_for("mean", []),
                )

    def test_worksheet_chosen_by_model_group_mean(self):
        tables = [
            {
                "file": "Input.xlsx",
                "sheet": {"name": "Other", "rows": [["Discount"], [15]]},
            },
            {
                "file": "Input.xlsx",
                "sheet": {
                    "name": "Monthly",
                    "rows": [
                        ["Area", "Sales"],
                        ["South", 12],
                        ["South", 18],
                        ["North", 20],
                        ["North", None],
                    ],
                },
            },
        ]
        model = Mock(
            side_effect=[
                '{"sheet":"2"}',
                '{"method":"group_mean","fields":["Sales","Area"]}',
            ]
        )
        result = guide(
            {
                "platform": "tableau",
                "question": "Average Sales by Area",
                "tables": tables,
            },
            model,
        )
        self.assertEqual(model.call_count, 2)
        for text in (
            "Area to Rows",
            "Sales to Text",
            "Measure > Average",
            "South → 15",
            "North → 20",
        ):
            self.assertIn(text, result)

    def test_numeric_worksheet_check_ignores_blanks(self):
        req = {
            "platform": "spss",
            "question": "Mean Score",
            "table": {
                "file": "Study.sav",
                "sheet": {"name": "Data", "rows": [["Score"], [2], [None], [6]]},
            },
        }
        self.assertIn("**4**", guide(req, ask_for("mean", ["Score"])))

    def test_multiple_regression_computes_coefficients_and_refuses_singular_design(
        self,
    ):
        cols = ["Sales", "Price", "Spend"]
        rows = [cols, [4, 0, 0], [6, 1, 0], [7, 0, 1], [9, 1, 1], [None, 0, 0]]
        req = {
            "platform": "spss",
            "question": "Predict Sales from Price and Spend",
            "table": {"file": "Marketing.csv", "sheet": {"name": "Data", "rows": rows}},
        }
        model = ask_for("linear", cols)
        answer = guide(req, model)
        for text in (
            "complete cases = 4",
            "Constant B = 4",
            "Price B = 2",
            "Spend B = 3",
            "R Square = 1",
        ):
            self.assertIn(text, answer)
        for row in rows[1:]:
            row[2] = row[1]
        self.assertIn("do not identify unique", guide(req, model))

    def test_ambiguous_or_unsupported_procedure(self):
        req = {
            "platform": "tableau",
            "question": "Do multiple logistic regression",
            "columns": ["A", "B", "C"],
        }
        self.assertIn("Please specify", guide(req, ask_for("clarify", [])))
        with self.assertRaises(ValueError):
            guide(req, ask_for("logistic", ["A", "B", "C"]))

    def test_cluster_count_must_come_from_question(self):
        req = {
            "platform": "spss",
            "question": "Cluster Sales and Visits with k-means",
            "columns": ["Sales", "Visits"],
        }
        model = ask_for("kmeans", req["columns"])
        self.assertIn("How many clusters", guide(req, model))
        req["question"] += " into 3 clusters"
        self.assertIn("Number of Clusters to 3", guide(req, model))


class WindowsRuntime(unittest.TestCase):
    def test_device_discovery(self):
        devices = "Vulkan0: NVIDIA GPU\n  Vulkan1: Intel Arc A750\nVulkan2: Intel Iris Xe Graphics\n"
        self.assertEqual(runtime.intel_device(devices), "Vulkan2")
        self.assertIsNone(runtime.intel_device("Vulkan0: AMD Radeon"))

    def test_config_drives_cpu_and_gpu_arguments(self):
        catalog = json.loads((runtime.SHARED / "config/models.json").read_text())
        row = catalog["desktop_models"][0]
        self.assertEqual(catalog["default_model"], row["local"])
        for dev in ("none", "Vulkan2"):
            args = runtime.command(
                "engine.exe", dev, row, row["parameters"], 39001, "temporary", 4
            )
            for opt, expected in {
                "--ctx-size": "4096",
                "--ubatch-size": "128",
                "--device": dev,
                "--gpu-layers": "0" if dev == "none" else "auto",
                "--port": "39001",
                "--host": "127.0.0.1",
                "--alias": row["local"],
                "--threads": "4",
                "--reasoning": "off",
                "--cache-ram": "0",
            }.items():
                self.assertEqual(args[args.index(opt) + 1], expected)
            self.assertIn("--offline", args)
            self.assertIn("--log-disable", args)

    def test_auto_mode_falls_back_after_driver_failure(self):
        with (
            patch.object(runtime, "binary", side_effect=lambda name: name),
            patch.object(
                runtime.subprocess, "run", side_effect=OSError("unsupported driver")
            ),
        ):
            self.assertEqual(list(runtime.backends("auto")), [("cpu", "none")])
            self.assertEqual(list(runtime.backends("intel")), [])

    def test_request_parameters_propagate(self):
        s = runtime.chat_server
        params = {
            "temperature": 0,
            "seed": 42,
            "top_p": 0.9,
            "top_k": 20,
            "repeat_penalty": 1.0,
            "max_tokens": 768,
        }
        with (
            patch.object(s, "MODEL_PARAMETERS", params),
            patch.object(s, "MODEL_PROMPT", "Use exact field names."),
        ):
            body = s.ChatHandler._llama_chat_request(
                {"model": "local", "messages": [{"role": "user", "content": "Hello"}]},
                {},
                False,
            )
        self.assertEqual(body["messages"][0]["role"], "system")
        for name, value in params.items():
            self.assertEqual(body[name], value)
