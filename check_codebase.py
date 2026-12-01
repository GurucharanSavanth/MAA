"""Run local regression and source checks. Exit nonzero when a check fails."""

from pathlib import Path
import ast
import json
import re
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True


def main():
    failed = []
    for path in [
        *ROOT.glob("*.py"),
        *(ROOT / "Shared").glob("*.py"),
        *(ROOT / "Windows").glob("*.py"),
        *(ROOT / "tests").glob("*.py"),
    ]:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as error:
            failed.append(str(error))
    for path in (ROOT / "Shared/config").glob("*.json"):
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except ValueError as error:
            failed.append(str(error))
    for tool in ("node", "pwsh"):
        binary = shutil.which(tool)
        if not binary and tool == "pwsh":
            binary = shutil.which("powershell.exe")
        if not binary:
            print("SKIP unavailable executable:", tool, flush=True)
            continue
        if tool == "node":
            html = (ROOT / "Shared/FastChatUI.html").read_text(encoding="utf-8")
            checks = [
                (["--check"], code)
                for code in re.findall(r"<script>(.*?)</script>", html, re.S)
            ]
        else:
            checks = [
                (
                    [
                        "-NoProfile",
                        "-Command",
                        "$bad=$false; Get-ChildItem Windows -Filter *.ps1 | ForEach-Object {"
                        "$errors=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
                        "$_.FullName,[ref]$null,[ref]$errors); if($errors){$errors;$bad=$true}}; if($bad){exit 1}",
                    ],
                    None,
                )
            ]
        for args, data in checks:
            if subprocess.run(
                [binary, *args], input=data, text=True, cwd=ROOT
            ).returncode:
                failed.append(str(args))
    tests = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    for failure in failed:
        print("FAIL", failure)
    return int(bool(failed) or not result.wasSuccessful())


if __name__ == "__main__":
    sys.exit(main())
