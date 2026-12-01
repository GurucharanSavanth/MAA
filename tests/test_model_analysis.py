import json
import unittest

from test_tables import workbook
from tabular import import_data
import table_agent


class ModelAnalysis(unittest.TestCase):
    def setUp(self):
        self.tables = [
            {"source": "file1", "file": "Sales.xlsx", "sheet": sheet}
            for sheet in import_data("xlsx", workbook())
        ]
        self.payload = {
            "question": "What did a typical sale bring in on average?",
            "tables": self.tables,
        }

    def test_plan_execution_and_interpretation(self):
        calls = []

        def model(messages, schema):
            calls.append(bool(schema))
            if schema:
                step_types = schema["oneOf"][0]["properties"]["steps"]["items"]["oneOf"]
                self.assertEqual(
                    set(step_types[0]["properties"]["source"]["enum"]), {"T1", "T2"}
                )
                catalog = json.loads(messages[-1]["content"])["catalogue"]
                self.assertEqual(catalog[0]["column_headers"]["C"], "Sales")
                return json.dumps(
                    {
                        "steps": [
                            {
                                "op": "aggregate",
                                "source": "T1",
                                "fields": ["Sales"],
                                "function": "AVERAGE",
                            }
                        ]
                    }
                )
            self.assertIn(
                "**25**", json.loads(messages[-1]["content"])["executed_results"][0]
            )
            return "This is the mean sale across the observed records."

        self.assertIn("AVERAGE(C3:C4)", table_agent.analyze(self.payload, model))
        self.assertEqual(calls, [True, False])

    def test_interpretation_numeric_guard(self):
        evidence = ["Sales.xlsx · FY 26\n\n`=AVERAGE(C3:C4)` → **25**"]
        self.assertTrue(
            table_agent.interpretation_matches("The mean was 25.", evidence)
        )
        self.assertFalse(
            table_agent.interpretation_matches("The mean was 75.", evidence)
        )

    def test_repair_and_reject_invented_fields(self):
        count = 0

        def model(messages, schema):
            nonlocal count
            count += 1
            return json.dumps(
                {
                    "steps": [
                        {
                            "op": "aggregate",
                            "source": "T1",
                            "fields": ["invented"],
                            "function": "SUM",
                        }
                    ]
                }
            )

        with self.assertRaisesRegex(ValueError, "Unknown or ambiguous"):
            table_agent.analyze(self.payload, model)
        self.assertEqual(count, 2)

    def test_unclear_request_and_invalid_range(self):
        self.assertIn(
            "Which measure",
            table_agent.analyze(
                self.payload, lambda *_: '{"clarify":"Which measure?"}'
            ),
        )
        with self.assertRaisesRegex(ValueError, "outside"):
            table_agent.analyze(
                self.payload,
                lambda *_: (
                    '{"steps":[{"source":"T2","op":"formula","expression":"=Z999+1"}]}'
                ),
            )

    def test_ties_and_case_insensitive_groups(self):
        table = {
            "source": "book",
            "file": "Orders.csv",
            "sheet": {
                "name": "Data",
                "rows": [["Region", "Sales"], ["east", 3], ["West", 5], ["EAST", 2]],
            },
        }
        result = table_agent.evaluate(
            {"T1": table},
            {
                "source": "T1",
                "op": "rank",
                "fields": ["Region", "Sales"],
                "order": "top",
            },
            "Which regions tied?",
        )
        self.assertEqual(result.count("**5**"), 2)
        self.assertIn("east, West", result)
