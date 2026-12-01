import io
import random
import statistics
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Shared"))
from tabular import Calculator, import_data, solve
import openpyxl


def workbook():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "FY 26"
    sheet.append([])
    sheet.append(["Units", "Price", "Sales"])
    sheet.append([2, 7, "=A3*B3"])
    sheet.append([4, 9, "=A4*B4"])
    book.create_sheet("Other").append(["Other data"])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class Tables(unittest.TestCase):
    def test_workbook_coordinates_and_formula_cells(self):
        t, other = import_data("xlsx", workbook())
        self.assertEqual(other["name"], "Other")
        answer = solve(t, "What is the average of Sales?")
        self.assertIn("=AVERAGE(C3:C4)", answer)
        self.assertIn("**25**", answer)

    def test_cross_sheet_and_rounding(self):
        source = {"name": "Bob's Data", "rows": [[2.675, 3], [4, 5]]}
        target = {
            "name": "Output",
            "rows": [[{"formula": "=SUM('Bob''s Data'!A1:B2)"}]],
        }
        self.assertIn("**14.675**", solve(target, "=A1", [source]))
        self.assertIn("**2.68**", solve(target, "=ROUND('Bob''s Data'!A1,2)", [source]))
        source["rows"][0][0] = {"formula": "=Output!A1"}
        with self.assertRaisesRegex(ValueError, "Circular"):
            solve(target, "=A1", [source])

    def test_package(self):
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w") as z:
            z.writestr("Data/FY.xlsx", workbook())
            z.writestr("Report.twb", "<workbook/>")
        sheets = import_data("twbx", package.getvalue())
        self.assertEqual(len(sheets), 2)
        self.assertIn("Data/FY.xlsx", sheets[0]["name"])

    def test_tableau_unicode_export_and_csv_quotes(self):
        data = "Region\tSales\r\nಬೆಂಗಳೂರು\t12.5".encode("utf-16")
        self.assertEqual(import_data("csv", data)[0]["rows"][1], ["ಬೆಂಗಳೂರು", 12.5])
        data = b'ID,Label,Sales\n001,"a,b",0\n002,"a\nb",3\n'
        self.assertEqual(
            import_data("csv", data)[0]["rows"][1:],
            [["001", "a,b", 0], ["002", "a\nb", 3]],
        )

    def test_formula_precedence_and_conditions(self):
        cases = {
            "=2^3^2": 64,
            "=-2^2": 4,
            "=1+15%": 1.15,
            "=IF($A$1>0,3,1/0)": 3,
            "=SUM(A1:A3)": 6,
            '=SUMIF(B1:B3,"East",A1:A3)': 4,
            '=COUNTIF(A1:A3,">=2")': 2,
            "=SUMPRODUCT(A1:A3,A1:A3)": 14,
            "=ABS(-3)+SQRT(4)": 5,
        }
        calc = Calculator([[1, "East"], [2, "West"], [3, "east"]])
        for formula, expected in cases.items():
            with self.subTest(formula=formula):
                self.assertAlmostEqual(calc.formula(formula), expected)

    def test_randomized_statistics_and_regression(self):
        rng = random.Random(32768)
        for _ in range(80):
            x = [rng.randint(-50, 50) for _ in range(16)]
            y = [3 * v - 7 for v in x]
            calc = Calculator(list(zip(x, y)))
            for op, expected in [
                ("SUM", sum(x)),
                ("AVERAGE", sum(x) / len(x)),
                ("MEDIAN", statistics.median(x)),
                ("VAR.S", sum((v - statistics.mean(x)) ** 2 for v in x) / (len(x) - 1)),
                ("MAX", max(x)),
                ("MIN", min(x)),
            ]:
                self.assertAlmostEqual(calc.formula(f"={op}(A1:A16)"), expected)
            for op, expected in (
                ("SLOPE", 3),
                ("INTERCEPT", -7),
                ("RSQ", 1),
                ("CORREL", 1),
            ):
                self.assertAlmostEqual(calc.formula(f"={op}(B1:B16,A1:A16)"), expected)

    def test_invalid_or_ambiguous_operations(self):
        calc = Calculator([[{"formula": "=B1"}, {"formula": "=A1"}]])
        for formula in (
            "=A1",
            "=1/0",
            "=UNKNOWN(2)",
            "=SUM(A1:XFD1048576)",
            "=5foo",
            "=XFE1",
            "=SUM(1e999)",
            "=A0",
            "=1e-999",
            "=1//2",
            "=Sheet2!A1",
        ):
            with (
                self.subTest(formula=formula),
                self.assertRaises((ValueError, ArithmeticError)),
            ):
                calc.formula(formula)
        for q in ("sum of X", "sum of X where Y is positive", "average of missing"):
            with self.assertRaises(ValueError):
                solve({"name": "Test", "rows": [["X", "X"], [1, 2]]}, q)

    def test_blank_text_and_missing_pairs(self):
        calc = Calculator([[1, 3], [2, None], [3, 7], ["4", 99]])
        self.assertEqual(calc.formula("=COUNT(A1:A4)"), 3)
        self.assertEqual(calc.formula("=SLOPE(B1:B4,A1:A4)"), 2)
        self.assertEqual(calc.formula("=INTERCEPT(B1:B4,A1:A4)"), 1)

    def test_bad_inputs(self):
        for ext, data in [
            ("xlsx", b"bad"),
            ("csv", b"\xff"),
            ("tsv", b"a\x00b"),
            ("csv", b"A\n" + b"1\n" * 24000),
            ("csv", b"a\n1e-999\n"),
        ]:
            with (
                self.subTest(ext=ext),
                self.assertRaises((ValueError, zipfile.BadZipFile)),
            ):
                import_data(ext, data)

    def test_legacy_xls(self):
        try:
            import xlwt
        except ImportError:
            self.skipTest("xlwt fixture writer unavailable")
        b = xlwt.Workbook()
        s = b.add_sheet("Data")
        s.write(0, 0, "Price")
        s.write(1, 0, 4.5)
        out = io.BytesIO()
        b.save(out)
        self.assertIn(
            "**4.5**", solve(import_data("xls", out.getvalue())[0], "sum Price")
        )

    def test_native_spss(self):
        try:
            import pandas as pd
            import pyreadstat
        except ImportError:
            self.skipTest("SPSS reader or pandas fixture writer unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            for compressed in (False, True):
                ext = "zsav" if compressed else "sav"
                path = Path(tmp) / ("fixture." + ext)
                pyreadstat.write_sav(
                    pd.DataFrame({"Sales": [4.0, None, 12.0, 999.0]}),
                    str(path),
                    missing_ranges={"Sales": [999.0]},
                    compress=compressed,
                )
                sheet = import_data(ext, path.read_bytes())[0]
                self.assertIn("**8**", solve(sheet, "average of Sales"))
