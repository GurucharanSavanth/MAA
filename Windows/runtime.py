"""Run one local model and one loopback UI for the lifetime of this process."""

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

SHARED = Path(__file__).resolve().parents[1] / "Shared"
sys.path.insert(0, str(SHARED))
import chat_server

RELEASE = "b12855"
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pick_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def intel_device(output):
    matches = re.findall(r"^\s*(Vulkan\d+)\s*:\s*([^\n]+)", output, re.M)
    intel = [(device, name) for device, name in matches if "intel" in name.lower()]
    return next(
        (
            dev
            for dev, name in intel
            if re.search(r"integrated|iris|\bU?HD\b", name, re.I)
        ),
        intel[0][0] if intel else None,
    )


def binary(backend):
    # A locally compiled binary has priority over the release build.
    for folder in (f"native-{RELEASE}-{backend}", f"{RELEASE}-{backend}"):
        exe = SHARED / "bin" / folder / "llama-server.exe"
        if exe.is_file():
            return exe
    return None


def backends(mode):
    gpu = binary("vulkan")
    if gpu and mode != "cpu":
        try:
            listing = subprocess.run(
                [str(gpu), "--list-devices"], capture_output=True, timeout=20
            )
            device = intel_device(
                (listing.stdout + listing.stderr).decode(errors="replace")
            )
            if listing.returncode == 0 and device:
                yield gpu, device
        except (OSError, subprocess.TimeoutExpired):
            pass
    cpu = binary("cpu")
    if mode != "intel" and cpu:
        yield cpu, "none"


def command(exe, device, row, params, port, key, threads):
    args = [
        str(exe),
        "--model",
        str(SHARED / "models" / row["file"]),
        "--alias",
        row["local"],
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--api-key",
        key,
        "--parallel",
        "1",
        "--device",
        device,
        "--gpu-layers",
        "0" if device == "none" else str(params["gpu_layers"]),
        "--ctx-size",
        str(params["context"]),
        "--batch-size",
        str(params["batch"]),
        "--ubatch-size",
        str(params["microbatch"]),
        "--reasoning",
        params["reasoning"],
        "--cache-ram",
        "0",
        "--offline",
        "--no-webui",
        "--log-disable",
    ]
    if threads:
        args.extend(["--threads", str(threads), "--threads-batch", str(threads)])
    return args


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=6)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def start(row, params, mode, threads):
    key = secrets.token_urlsafe(32)
    for exe, device in backends(mode):
        for attempt in range(2):
            port = pick_port()
            endpoint = f"http://127.0.0.1:{port}"
            request = urllib.request.Request(
                endpoint + "/v1/models", headers={"Authorization": "Bearer " + key}
            )
            try:
                proc = subprocess.Popen(
                    command(exe, device, row, params, port, key, threads),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
            except OSError:
                break
            ready = False
            try:
                deadline = time.monotonic() + 150
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        with LOCAL_HTTP.open(request, timeout=1) as response:
                            models = json.load(response)["data"]
                        # /health can report loading even after the model list is published.
                        with LOCAL_HTTP.open(
                            endpoint + "/health", timeout=1
                        ) as response:
                            healthy = json.load(response).get("status") == "ok"
                        if (
                            healthy
                            and any(m["id"] == row["local"] for m in models)
                            and proc.poll() is None
                        ):
                            ready = True
                            return proc, endpoint, key, device
                    except (OSError, ValueError, KeyError):
                        pass
                    time.sleep(0.25)
            finally:
                if not ready:
                    stop(proc)
    raise RuntimeError(
        "No inference engine became ready. Check setup, available memory and permitted loopback access. Try --backend cpu."
    )


def verify_session(model):
    """Exercise the production HTTP routes on the currently selected hardware."""
    server = chat_server.ThreadedHTTPServer(("127.0.0.1", 0), chat_server.ChatHandler)
    url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(route, payload):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        req = urllib.request.Request(
            url + route, data=data, headers={"Content-Type": "application/json"}
        )
        with LOCAL_HTTP.open(req, timeout=300) as response:
            return json.load(response)

    try:
        sheet = post(
            "/api/table/import/csv", b"Sales,Spend,Region\n20,1,A\n40,2,A\n60,3,B\n"
        )["sheets"][0]
        table = {"file": "Check.csv", "source": "fixture", "sheet": sheet}
        cases = [
            (
                "Excel",
                "/api/table/ask",
                {"question": "What is the average of Sales?", "tables": [table]},
                ["AVERAGE(A2:A4)", "**40**"],
            ),
            (
                "SPSS",
                "/api/table/guide",
                {
                    "question": "Predict Sales from Spend using linear regression",
                    "platform": "spss",
                    "columns": ["Sales", "Spend"],
                },
                [
                    "Move Sales to Dependent",
                    "Move Spend to Independent(s)",
                    "Only column titles",
                ],
            ),
            (
                "Tableau",
                "/api/table/guide",
                {
                    "question": "Show the average of Sales by Region",
                    "platform": "tableau",
                    "tables": [table],
                },
                ["Region to Rows", "Measure > Average", "A → 30", "B → 60"],
            ),
        ]
        for name, route, payload, expected in cases:
            started = time.perf_counter()
            answer = post(route, {"model": model, **payload})["answer"]
            if not all(fragment in answer for fragment in expected):
                raise ValueError(f"{name} verification failed: {answer}")
            print(
                f"{name} check passed in {time.perf_counter() - started:.2f} seconds."
            )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=["auto", "intel", "cpu"], default="auto")
    parser.add_argument("--model", help="Installed catalog ID")
    parser.add_argument(
        "--threads", type=int, help="Override llama.cpp hardware thread selection"
    )
    parser.add_argument(
        "--gpu-layers",
        type=int,
        help="Override automatic offload with this many layers",
    )
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run three end-to-end analysis checks and exit",
    )
    args = parser.parse_args()
    if args.threads is not None and not 1 <= args.threads <= (os.cpu_count() or 1):
        parser.error("thread count must fit available logical processors")
    if args.gpu_layers is not None and args.gpu_layers < 0:
        parser.error("GPU layer count must be nonnegative")
    if os.name != "nt":
        parser.error("Use the Windows x64 launcher.")
    catalog = json.loads((SHARED / "config/models.json").read_text(encoding="utf-8"))
    selection = SHARED / "models/active.txt"
    selected = args.model or (
        selection.read_text(encoding="utf-8-sig").strip()
        if selection.exists()
        else catalog["default_model"]
    )
    row = next((m for m in catalog["desktop_models"] if m["local"] == selected), None)
    if row is None and re.fullmatch(r"custom-[a-z0-9][a-z0-9-]{0,63}", selected):
        custom = SHARED / "models" / (selected + ".json")
        if custom.is_file():
            row = json.loads(custom.read_text(encoding="utf-8-sig"))
            if row.get("local") != selected or row.get("file") != selected + ".gguf":
                parser.error("Invalid custom model configuration.")
    if not row or not (SHARED / "models" / row["file"]).is_file():
        parser.error("Selected model is missing. Run Windows/install.bat.")
    params = {**catalog["defaults"], **row.get("parameters", {})}
    if args.gpu_layers is not None:
        params["gpu_layers"] = args.gpu_layers
    proc, endpoint, key, device = start(row, params, args.backend, args.threads)
    try:
        chat_server.OLLAMA_HOST = endpoint
        chat_server.LLAMA_CPP_MODE = True
        chat_server.ENGINE_KEY = key
        chat_server.MODEL_PARAMETERS = params
        chat_server.MODEL_PROMPT = row.get("prompt", "")
        # Loopback traffic must stay local even on hosts with an HTTP proxy configured.
        urllib.request.install_opener(LOCAL_HTTP)
        print(
            f"Backend: {'CPU' if device == 'none' else 'Intel ' + device}. Press Ctrl+C to end this session."
        )
        if args.check:
            verify_session(row["local"])
        else:
            chat_server.serve(open_browser=not args.no_browser)
    finally:
        stop(proc)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
