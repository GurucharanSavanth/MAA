"""Local spreadsheet import and bounded numeric formula evaluation."""

import csv
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN, ROUND_UP, localcontext
import datetime
import io
import json
import math
import operator
import sys
import re
import statistics
import zipfile
from pathlib import Path

# These pure-Python wheels ship with their licenses and work without pip.
for wheel in sorted((Path(__file__).resolve().parent / "readers").glob("*.whl")):
    sys.path.insert(0, str(wheel))

MAX_CELLS = 24000
MAX_BYTES = 256 * 1024
CELL = r"[A-Za-z]{1,3}[1-9][0-9]{0,6}"
NUMBER = re.compile(r"[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?\Z")


def letters(index):
    name = ""
    while index:
        index, digit = divmod(index - 1, 26)
        name = chr(65 + digit) + name
    return name


def scalar(value):
    if isinstance(value, (datetime.date, datetime.time, datetime.timedelta)):
        return {"date": str(value)}
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("A numeric cell is outside the supported finite range.")
    if value is not None and not isinstance(value, (int, float, str, bool, dict)):
        raise ValueError("Unsupported cell type.")
    return value


def csv_cell(value):
    if value == "":
        return None
    if NUMBER.fullmatch(value):
        number = float(value)
        if number == 0 and any(c in "123456789" for c in value.lower().split("e")[0]):
            raise ValueError("A numeric value is too small to represent.")
        if (
            len(value.lower().split("e")[0].strip("+-").replace(".", "").lstrip("0"))
            > 15
        ):
            return (
                value  # Preserve long identifiers and high precision decimals as text.
            )
        return scalar(number)
    return value


def import_data(ext, raw):
    sheets = []
    cells = 0

    def add(name, rows):
        nonlocal cells
        result = []
        for row in rows:
            cells += max(1, len(row))
            if cells > MAX_CELLS:
                raise ValueError(
                    f"Workbook exceeds {MAX_CELLS:,} cells. Export a smaller table."
                )
            result.append([scalar(v) for v in row])
        if any(any(v is not None for v in row) for row in result):
            sheets.append({"name": name, "rows": result})

    if ext in ("csv", "tsv"):
        encoding = (
            "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        )
        text = raw.decode(encoding)
        if "\0" in text:
            raise ValueError("Unsupported text encoding.")
        delimiter = (
            "\t"
            if ext == "tsv"
            or "\t" in text.partition("\n")[0]
            and "," not in text.partition("\n")[0]
            else ","
        )
        add(
            "Data",
            (
                [csv_cell(v) for v in row]
                for row in csv.reader(
                    io.StringIO(text, newline=""), delimiter=delimiter, strict=True
                )
            ),
        )
    elif ext == "twbx":
        with zipfile.ZipFile(io.BytesIO(raw)) as package:
            members = package.infolist()
            if len(members) > 2000 or sum(m.file_size for m in members) > 16 * 1024**2:
                raise ValueError("Tableau package exceeds the expanded file limit.")
            for member in members:
                suffix = Path(member.filename).suffix.lower()[1:]
                if suffix in ("hyper", "tde"):
                    raise ValueError(
                        "Export the Tableau extract or crosstab to CSV or XLSX."
                    )
                if suffix in ("xlsx", "xls", "csv", "tsv"):
                    for table in import_data(suffix, package.read(member)):
                        add(member.filename + " / " + table["name"], table["rows"])
                        sheets[-1].update(
                            workbook=member.filename, sheetName=table["name"]
                        )
    elif ext in ("xlsx", "xlsm"):
        import openpyxl

        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if (
                len(archive.infolist()) > 2000
                or sum(i.file_size for i in archive.infolist()) > 16 * 1024**2
            ):
                raise ValueError("Workbook exceeds the expanded file limit.")
        book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, keep_links=False)
        try:
            for sheet in book.worksheets:
                # Producers sometimes write a stale dimension. Read actual cells.
                sheet.reset_dimensions()

                def values():
                    for row in sheet.iter_rows():
                        yield [
                            (
                                {"formula": c.value}
                                if c.data_type == "f" and isinstance(c.value, str)
                                else {"error": str(c.value)}
                                if c.data_type in ("e", "f")
                                else c.value
                            )
                            for c in row
                        ]

                add(sheet.title, values())
        finally:
            book.close()
    elif ext == "xls":
        import xlrd

        book = xlrd.open_workbook(file_contents=raw, on_demand=True)
        try:
            for sheet in book.sheets():

                def legacy(cell):
                    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        return None
                    if cell.ctype == xlrd.XL_CELL_ERROR:
                        return {
                            "error": xlrd.error_text_from_code.get(
                                cell.value, "Excel error"
                            )
                        }
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        return {
                            "date": xlrd.xldate_as_datetime(
                                cell.value, book.datemode
                            ).isoformat()
                        }
                    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        return bool(cell.value)
                    return cell.value

                add(
                    sheet.name,
                    ([legacy(c) for c in sheet.row(i)] for i in range(sheet.nrows)),
                )
        finally:
            book.release_resources()
    elif ext in ("sav", "zsav"):
        import pyreadstat

        _, meta = pyreadstat.read_sav(
            io.BytesIO(raw), metadataonly=True, output_format="dict"
        )
        names = meta.column_names
        if not names or len(names) > MAX_CELLS:
            raise ValueError("Invalid SPSS variable count.")
        limit = MAX_CELLS // len(names)
        cols, _ = pyreadstat.read_sav(
            io.BytesIO(raw), row_limit=limit + 1, output_format="dict"
        )
        from itertools import chain

        add("Data", chain([names], zip(*(cols[n] for n in names))))
        sheets[-1]["variableLabels"] = {n:v for n,v in zip(names,meta.column_labels) if v}
        sheets[-1]["valueLabels"] = meta.variable_value_labels
    else:
        raise ValueError("Unsupported table format.")
    if not sheets:
        raise ValueError("No populated worksheets or data tables found.")
    if (
        len(json.dumps(sheets, ensure_ascii=False, separators=(",", ":")).encode())
        > MAX_BYTES
    ):
        raise ValueError("Mapped workbook exceeds 256 KiB. Export a smaller table.")
    return sheets


FUNCTIONS = {
    "SUM": math.fsum,
    "AVERAGE": statistics.mean,
    "MEDIAN": statistics.median,
    "COUNT": len,
    "MIN": min,
    "MAX": max,
    "STDEV.S": statistics.stdev,
    "STDEV.P": statistics.pstdev,
    "VAR.S": statistics.variance,
    "VAR.P": statistics.pvariance,
}
PAIRED = {"CORREL", "SLOPE", "INTERCEPT", "RSQ"}
TOKEN = re.compile(
    r"\s*(?:(?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:E[+-]?[0-9]+)?)"
    r"|(?P<sheet>'(?:[^']|'')+')"
    r'|(?P<word>\$?[A-Z_][A-Z0-9_.$]*)|(?P<string>"(?:[^"]|"")*")|(?P<op><>|<=|>=|[!<>=+*/^%:,()-]))',
    re.I,
)
PRECEDENCE = {
    "=": 1,
    "<>": 1,
    "<": 1,
    ">": 1,
    "<=": 1,
    ">=": 1,
    "+": 2,
    "-": 2,
    "*": 3,
    "/": 3,
    "^": 4,
}
COMPARE = {
    "=": operator.eq,
    "<>": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "<=": operator.le,
    ">=": operator.ge,
}


def finite_literal(token):
    n = float(token)
    if not math.isfinite(n) or (
        n == 0 and any(c in "123456789" for c in token.lower().split("e")[0])
    ):
        raise ValueError("Numeric literal is outside the supported range.")
    return n


class Expression:
    """Parse the supported Excel expression grammar, including left-associative exponentiation."""

    def __init__(self, expr):
        self.tokens = []
        offset = 0
        while offset < len(expr):
            match = TOKEN.match(expr, offset)
            if not match or len(self.tokens) >= 150:
                raise ValueError("Unsupported or excessively complex Excel formula.")
            self.tokens.append((match.lastgroup, match.group(match.lastgroup)))
            offset = match.end()
        self.tokens.append(("end", ""))
        self.i = 0

    def accept(self, value):
        if self.tokens[self.i][1] == value:
            self.i += 1
            return True
        return False

    def require(self, value):
        if not self.accept(value):
            raise ValueError(f"Expected {value!r} in formula.")

    def reference(self, start):
        pattern = r"\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}"
        if not re.fullmatch(pattern, start, re.I):
            raise ValueError("Expected an Excel cell reference.")
        start = start.replace("$", "")
        if not self.accept(":"):
            return ("cell", start)
        end = self.tokens[self.i][1]
        if not re.fullmatch(pattern, end, re.I):
            raise ValueError("Invalid end of range.")
        self.i += 1
        return ("range", start, end.replace("$", ""))

    def expression(self, level=1):
        kind, token = self.tokens[self.i]
        if kind == "end":
            raise ValueError("Incomplete formula.")
        self.i += 1
        if kind in ("word", "sheet", "number") and self.accept("!"):
            name = token[1:-1].replace("''", "'") if kind == "sheet" else token
            start = self.tokens[self.i][1]
            self.i += 1
            left = ("qualified", name, self.reference(start))
        elif token in ("+", "-"):
            left = ("unary", token, self.expression(5))
        elif token == "(":
            left = self.expression()
            self.require(")")
        elif kind == "number":
            left = ("literal", finite_literal(token))
        elif kind == "string":
            left = ("literal", token[1:-1].replace('""', '"'))
        elif kind == "word" and self.accept("("):
            args = []
            if not self.accept(")"):
                args.append(self.expression())
                while self.accept(","):
                    args.append(self.expression())
                self.require(")")
            left = ("call", token.upper(), args)
        elif kind == "word":
            left = self.reference(token)
        else:
            raise ValueError("Invalid operand in formula.")
        while self.accept("%"):
            left = ("binary", "/", left, ("literal", 100))
        while PRECEDENCE.get(self.tokens[self.i][1], 0) >= level:
            op = self.tokens[self.i][1]
            self.i += 1
            left = ("binary", op, left, self.expression(PRECEDENCE[op] + 1))
        return left


class Calculator:
    def __init__(self, rows):
        self.rows = rows
        self.cache = {}
        self.active = set()
        self.steps = 0
        self.peers = {}
        self.strict_bounds = False
        self.width = max(map(len, rows), default=0)

    def tick(self):
        self.steps += 1
        if self.steps > 200000:
            raise ValueError("Calculation work limit exceeded.")

    def position(self, ref):
        match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", ref.upper())
        if not match:
            raise ValueError("Invalid cell reference.")
        col = 0
        for char in match[1]:
            col = col * 26 + ord(char) - 64
        if col > 16384 or int(match[2]) > 1048576:
            raise ValueError("Cell reference is outside Excel worksheet bounds.")
        return int(match[2]) - 1, col - 1

    def cell(self, row, col):
        self.tick()
        if self.strict_bounds and (row >= len(self.rows) or col >= self.width):
            raise ValueError("Generated reference is outside the populated worksheet area.")
        key = row, col
        if key in self.cache:
            return self.cache[key]
        if key in self.active or len(self.active) > 48:
            raise ValueError("Circular or excessively deep formula dependency.")
        value = (
            self.rows[row][col]
            if row < len(self.rows) and col < len(self.rows[row])
            else None
        )
        if isinstance(value, dict):
            if "date" in value:
                raise ValueError("Excel date arithmetic requires a date-aware engine.")
            if "formula" not in value:
                raise ValueError(
                    f"Cell {letters(col + 1)}{row + 1} contains an Excel error."
                )
            self.active.add(key)
            try:
                value = self.formula(value["formula"])
            finally:
                self.active.remove(key)
        self.cache[key] = value
        return value

    def formula(self, formula):
        expr = formula.strip()
        if not expr.startswith("=") or len(expr) > 1024:
            raise ValueError(
                "Enter an Excel formula beginning with = (up to 1024 characters)."
            )
        parser = Expression(expr[1:].strip())
        tree = parser.expression()
        parser.require("")
        return self.numeric(self.node(tree))

    @staticmethod
    def numeric(value):
        if value is None:
            return 0
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("A finite numeric operand is required.")
        return value

    def node(self, node):
        self.tick()
        kind, *args = node
        if kind == "literal":
            return args[0]
        if kind == "qualified":
            name, reference = args
            peer = self.peers.get(name.casefold())
            if peer is None:
                raise ValueError(f"Worksheet {name!r} is unavailable.")
            return peer.node(reference)
        if kind == "cell":
            return self.cell(*self.position(args[0]))
        if kind == "unary":
            n = self.numeric(self.node(args[1]))
            return -n if args[0] == "-" else n
        if kind == "binary":
            op, left, right = args
            a, b = self.node(left), self.node(right)
            if op in COMPARE:
                if isinstance(a, str) and isinstance(b, str):
                    return COMPARE[op](a.casefold(), b.casefold())
                return COMPARE[op](self.numeric(a), self.numeric(b))
            arithmetic = {
                "+": operator.add,
                "-": operator.sub,
                "*": operator.mul,
                "/": operator.truediv,
                "^": math.pow,
            }
            return self.numeric(arithmetic[op](self.numeric(a), self.numeric(b)))
        if kind == "range":
            r1, c1 = self.position(args[0])
            r2, c2 = self.position(args[1])
            if r2 < r1 or c2 < c1 or (1 + r2 - r1) * (1 + c2 - c1) > MAX_CELLS:
                raise ValueError("Range is reversed or exceeds the cell limit.")
            return [
                self.cell(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)
            ]
        fn, operands = args
        if fn == "IF" and len(operands) == 3:
            condition = self.node(operands[0])
            if type(condition) not in (bool, float, int):
                raise ValueError("IF requires a numeric or logical condition.")
            return self.node(operands[1] if condition else operands[2])
        args = [self.node(arg) for arg in operands]
        if fn in ("ROUND", "ROUNDUP", "ROUNDDOWN") and len(args) == 2:
            value, places = map(self.numeric, args)
            if int(places) != places or abs(places) > 100:
                raise ValueError(
                    "Rounding requires integer places between -100 and 100."
                )
            modes = {
                "ROUND": ROUND_HALF_UP,
                "ROUNDUP": ROUND_UP,
                "ROUNDDOWN": ROUND_DOWN,
            }
            with localcontext() as context:
                context.prec = 450
                return float(
                    Decimal(str(value)).quantize(
                        Decimal(1).scaleb(-int(places)), rounding=modes[fn]
                    )
                )
        if fn in ("ABS", "SQRT") and len(args) == 1:
            n = self.numeric(args[0])
            return abs(n) if fn == "ABS" else math.sqrt(n)
        if fn in ("COUNTIF", "SUMIF") and len(args) in (
            (2,) if fn == "COUNTIF" else (2, 3)
        ):
            candidates, criterion = args[:2]
            amounts = args[2] if len(args) == 3 else candidates
            if (
                not isinstance(candidates, list)
                or not isinstance(amounts, list)
                or len(amounts) != len(candidates)
            ):
                raise ValueError("Conditional aggregation requires matching ranges.")
            if len(args) == 3:
                spans = [
                    n[2] if n[0] == "qualified" else n
                    for n in (operands[0], operands[2])
                ]
                if any(n[0] != "range" for n in spans):
                    raise ValueError("SUMIF requires cell ranges.")
                shapes = []
                for _, start, end in spans:
                    r, c = self.position(start)
                    rr, cc = self.position(end)
                    shapes.append((rr - r, cc - c))
                if shapes[0] != shapes[1]:
                    raise ValueError("SUMIF requires identically shaped ranges.")
            if isinstance(criterion, str):
                if not criterion or any(c in criterion for c in "*?~"):
                    raise ValueError("Empty and wildcard criteria are unsupported.")
                parts = re.fullmatch(r"(<=|>=|<>|=|<|>)?(.*)", criterion)
                op, target = parts[1] or "=", parts[2]
                if NUMBER.fullmatch(target):
                    target = finite_literal(target)
                elif op not in ("=", "<>"):
                    raise ValueError("Text criteria support equality and inequality.")
            else:
                op, target = "=", self.numeric(criterion)
            matches = []
            for i, item in enumerate(candidates):
                if item is None or type(item) is bool:
                    raise ValueError("Blank or logical criteria cells require Excel.")
                if type(target) in (int, float):
                    if isinstance(item, str) and NUMBER.fullmatch(item):
                        raise ValueError(
                            "Convert text-formatted numbers before using numeric criteria."
                        )
                    if type(item) not in (int, float):
                        raise ValueError("Mixed-type criteria ranges require Excel.")
                    matches.append(COMPARE[op](item, target))
                else:
                    if not isinstance(item, str):
                        raise ValueError("Mixed-type criteria ranges require Excel.")
                    matches.append(COMPARE[op](item.casefold(), target.casefold()))
            if fn == "COUNTIF":
                return sum(matches)
            return math.fsum(
                v
                for v, keep in zip(amounts, matches)
                if keep and type(v) in (int, float)
            )
        if fn == "SUMPRODUCT" and args and all(op[0] == "range" for op in operands):
            shapes = []
            for _, start, end in operands:
                r1, c1 = self.position(start)
                r2, c2 = self.position(end)
                shapes.append((r2 - r1, c2 - c1))
            if len(set(shapes)) != 1:
                raise ValueError("SUMPRODUCT requires identically shaped ranges.")
            return math.fsum(
                math.prod(0 if type(v) not in (int, float) else v for v in row)
                for row in zip(*args)
            )
        if fn in FUNCTIONS and any(
            op[0] == "literal" and isinstance(a, str) for op, a in zip(operands, args)
        ):
            raise ValueError("Text literals in aggregate functions are unsupported.")
        if fn in FUNCTIONS and args:
            args = [
                int(a) if type(a) is bool and op[0] != "cell" else a
                for a, op in zip(args, operands)
            ]
            nums = [
                n
                for a in args
                for n in (a if isinstance(a, list) else [a])
                if type(n) in (int, float)
            ]
            if not nums and fn in ("MIN", "MAX"):
                return 0
            return self.numeric(FUNCTIONS[fn](nums))
        if fn in PAIRED and len(args) == 2 and all(isinstance(a, list) for a in args):
            if len(args[0]) != len(args[1]):
                raise ValueError("Paired ranges must have equal length.")
            pairs = [
                (a, b)
                for a, b in zip(*args)
                if type(a) in (int, float) and type(b) in (int, float)
            ]
            if len(pairs) < 2:
                raise ValueError("At least two complete numeric pairs are required.")
            y, x = zip(*pairs)
            if fn in ("CORREL", "RSQ"):
                r = statistics.correlation(x, y)
                return r if fn == "CORREL" else r * r
            fit = statistics.linear_regression(x, y)
            return fit.slope if fn == "SLOPE" else fit.intercept
        raise ValueError(f"Unsupported function or arguments: {fn}.")


ALIASES = {
    "sum": "SUM",
    "total": "SUM",
    "mean": "AVERAGE",
    "average": "AVERAGE",
    "median": "MEDIAN",
    "count": "COUNT",
    "minimum": "MIN",
    "min": "MIN",
    "maximum": "MAX",
    "max": "MAX",
    "sample variance": "VAR.S",
    "population variance": "VAR.P",
    "sample standard deviation": "STDEV.S",
    "population standard deviation": "STDEV.P",
}


def solve(sheet, question, siblings=()):
    rows = sheet["rows"]
    if (
        not isinstance(rows, list)
        or not rows
        or any(not isinstance(row, list) for row in rows)
    ):
        raise ValueError("Invalid worksheet rows.")
    if sum(max(1, len(row)) for row in rows) > MAX_CELLS:
        raise ValueError("Worksheet exceeds the cell limit.")
    question = question.strip()
    calc = Calculator(rows)
    peers = {sheet.get("sheetName", sheet["name"]).casefold(): calc}
    for sibling in siblings:
        if sibling.get("workbook") != sheet.get("workbook"):
            continue
        name = sibling.get("sheetName", sibling["name"]).casefold()
        if name not in peers:
            peers[name] = Calculator(sibling["rows"])
    for peer in peers.values():
        peer.peers = peers
    if question.startswith("="):
        value = calc.formula(question)
        return f"Worksheet: {sheet['name']}\n\nExcel formula: `{question}`\n\nResult: **{value:.15g}**"
    header = next(
        (i for i, row in enumerate(rows) if any(v is not None for v in row)), None
    )
    if header is None:
        raise ValueError("Empty worksheet.")
    names = rows[header]
    question = re.sub(
        r"^(?:(?:what is|calculate|compute|find|give me)\s+)?(?:the\s+)?",
        "",
        question.rstrip("?. "),
        flags=re.I,
    )

    def column(label):
        match = [
            i
            for i, v in enumerate(names)
            if isinstance(v, str) and v.strip().casefold() == label.strip().casefold()
        ]
        if len(match) != 1:
            raise ValueError(
                f"Expected one column named {label!r}. Available headers: {names}"
            )
        if header + 1 >= len(rows):
            raise ValueError("No data rows below the header.")
        col = letters(match[0] + 1)
        return f"{col}{header + 2}:{col}{len(rows)}"

    pair = re.fullmatch(
        r"(?:pearson )?correlation (?:between |of )?(.+?) and (.+)", question, re.I
    )
    regression = re.fullmatch(
        r"(?:simple linear |linear )?regression (?:of )?(.+?) on (.+)", question, re.I
    )
    if pair or regression:
        fields = (pair or regression).groups()
        refs = [column(f) for f in fields]
        functions = ["CORREL"] if pair else ["SLOPE", "INTERCEPT", "RSQ"]
    else:
        agg = re.fullmatch("(" + "|".join(ALIASES) + r") (?:of )?(.+)", question, re.I)
        if not agg:
            raise ValueError(
                "Try ‘average of Sales’, ‘correlation between X and Y’, ‘regression of Y on X’, or a same-sheet Excel formula such as =SUM(B2:B6)."
            )
        fields = [agg[2]]
        refs = [column(agg[2])]
        functions = [ALIASES[agg[1].lower()]]
    result = [
        f"Worksheet: {sheet['name']}",
        "1. Match the columns: "
        + ", ".join(f"{f} → {r}" for f, r in zip(fields, refs)),
        "2. In an empty cell on this worksheet, enter:",
    ]
    for fn in functions:
        formula = f"={fn}({','.join(refs)})"
        result.append(f"`{formula}` → **{calc.formula(formula):.15g}**")
    if regression:
        result.append(f"Prediction = intercept + slope × {fields[1]}.")
    return "\n\n".join(result)
