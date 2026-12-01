#!/usr/bin/env python3
"""Loopback chat and analysis server. Session data stays in memory."""
import base64
import binascii
import http.client
import http.server
import json
import os
import sys
import urllib.request
import urllib.error
import threading
import webbrowser
import time
import platform
import ctypes
import mimetypes
import uuid
from urllib.parse import urlparse

# The Windows embedded interpreter can omit the script directory from sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tabular
import table_agent
import software_guides

# Optional: psutil for hardware stats (graceful fallback to native APIs if not installed)
try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

# ── Configuration ──────────────────────────────────────────────
ENGINE_KEY = ""
MODEL_PARAMETERS = {}
MODEL_PROMPT = ""
OLLAMA_HOST = "http://127.0.0.1:11434"
LLAMA_CPP_MODE = False
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(SCRIPT_DIR, "FastChatUI.html")
SESSION_CHATS = []
SESSION_SETTINGS = {}
MIB = 1024 * 1024
MAX_CHAT_BYTES = 32 * MIB
MAX_HISTORY_BYTES = 128 * MIB
MAX_SETTINGS_BYTES = 256 * 1024

# Lock shared file persistence paths to avoid concurrent write corruption.
DATA_FILE_LOCK = threading.RLock()
CHAT_HISTORY_REVISION = f'"{uuid.uuid4().hex}"'
# ── Pure-Python Hardware Stats (no psutil needed) ──────────────
_cpu_times_last = None  # (idle, total) from previous sample

def _get_hw_stats():
    """Return (cpu_percent, ram_percent) using only stdlib / ctypes."""
    global _cpu_times_last  # must be at top of function, before any branch uses it

    if HAS_PSUTIL:
        cpu = round(psutil.cpu_percent(interval=0.25), 1)
        ram = round(psutil.virtual_memory().percent, 1)
        return cpu, ram

    plat = platform.system()

    # ── Windows ──────────────────────────────────────────────────
    if plat == "Windows":
        # RAM via GlobalMemoryStatusEx
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength",                ctypes.c_ulong),
                ("dwMemoryLoad",            ctypes.c_ulong),
                ("ullTotalPhys",            ctypes.c_ulonglong),
                ("ullAvailPhys",            ctypes.c_ulonglong),
                ("ullTotalPageFile",        ctypes.c_ulonglong),
                ("ullAvailPageFile",        ctypes.c_ulonglong),
                ("ullTotalVirtual",         ctypes.c_ulonglong),
                ("ullAvailVirtual",         ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]
        msx = MEMORYSTATUSEX()
        msx.dwLength = ctypes.sizeof(msx)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(msx))
        ram = float(msx.dwMemoryLoad)

        # CPU via GetSystemTimes (idle/kernel/user tick counts)
        FILETIME = ctypes.c_ulonglong
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        idle_v = idle.value
        total_v = kern.value + user.value
        if _cpu_times_last is None:
            # First call — sleep briefly and sample again
            time.sleep(0.25)
            idle2, kern2, user2 = FILETIME(), FILETIME(), FILETIME()
            ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle2), ctypes.byref(kern2), ctypes.byref(user2))
            d_idle  = idle2.value - idle_v
            d_total = (kern2.value + user2.value) - total_v
            _cpu_times_last = (idle2.value, kern2.value + user2.value)
        else:
            prev_idle, prev_total = _cpu_times_last
            d_idle  = idle_v  - prev_idle
            d_total = total_v - prev_total
            _cpu_times_last = (idle_v, total_v)

        cpu = round((1.0 - d_idle / max(d_total, 1)) * 100.0, 1)
        cpu = max(0.0, min(100.0, cpu))
        return cpu, ram

    return None, None

def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ChatHandler(http.server.BaseHTTPRequestHandler):
    """Handles all HTTP requests for the Portable AI Chat."""

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # Reload, navigation, and Stop can close an in-flight connection.
            pass

    def _read_body(self, limit):
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "Transfer-Encoding is unsupported. Send Content-Length.")
        lengths = self.headers.get_all("Content-Length", [])
        length = _safe_int(lengths[0], -1) if len(lengths) == 1 else 0
        if len(lengths) > 1 or length < 0:
            raise RequestError(400, "Invalid Content-Length.")
        if length > limit:
            raise RequestError(413, f"Request exceeds the {limit // 1024:,} KiB limit.")
        previous_timeout = self.connection.gettimeout()
        self.connection.settimeout(30)
        try:
            body = self.rfile.read(length) if length else b""
        except TimeoutError as exc:
            raise RequestError(408, "Timed out reading request body.") from exc
        finally:
            self.connection.settimeout(previous_timeout)
        if len(body) != length:
            raise RequestError(400, "Incomplete request body.")
        return body

    @staticmethod
    def _parse_json(body, expected_type):
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise RequestError(400, "Invalid JSON body.") from exc
        if not isinstance(payload, expected_type):
            kind = "array" if expected_type is list else "object"
            raise RequestError(400, f"Expected a JSON {kind}.")
        return payload

    def _send_json(self, status, payload, *, etag=None):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if etag is not None:
            self.send_header("ETag", etag)
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; worker-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        super().end_headers()

    def _cors_headers(self):
        self.send_header("Vary", "Origin")
        if self._same_origin(self.headers.get("Origin")):
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, If-Match")

    def parse_request(self):
        if not super().parse_request():
            return False
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
            self.send_error(403, "Use the local server address.")
            return False
        return True

    def _same_origin(self, origin):
        host = self.headers.get("Host")
        return bool(host and origin in {f"http://{host}", f"https://{host}"})

    def _check_origin(self):
        origin = self.headers.get("Origin")
        if origin is None or self._same_origin(origin):
            return True
        self._send_json(403, {"error": "Use the chat server's own origin."})
        return False

    def do_OPTIONS(self):
        """Handle CORS preflight."""
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    # ── Routing ────────────────────────────────────────────────
    def do_GET(self):
        path = urlparse(self.path).path

        # Serve the main UI
        if path in {"/", "/index.html", "/FastChatUI.html"}:
            self._serve_html()

        # Chat data API
        elif path == "/api/chats":
            self._get_chats()

        # Settings API
        elif path == "/api/settings":
            self._get_settings()

        # Hardware stats API
        elif path == "/api/stats":
            self._get_stats()

        # Proxy Ollama API
        elif path.startswith("/ollama/"):
            self._proxy_ollama("GET")

        else:
            # Try serving static files from SCRIPT_DIR
            self._serve_static(path)

    def do_POST(self):
        if not self._check_origin():
            return
        path = urlparse(self.path).path

        if path == "/api/chats":
            self._save_chats()

        elif path == "/api/settings":
            self._save_settings()

        elif path.startswith("/api/table/import/") or path in ("/api/table/solve", "/api/table/ask", "/api/table/guide"):
            self._table_request(path)

        # Proxy Ollama API
        elif path.startswith("/ollama/"):
            self._proxy_ollama("POST")

        else:
            self.send_response(404)
            self._cors_headers()
            self.end_headers()

    def _table_request(self, path):
        try:
            if path in {"/api/table/ask", "/api/table/guide"}:
                payload = self._parse_json(self._read_body(MAX_CHAT_BYTES), dict)
                model = payload.get("model")
                if not isinstance(model, str) or not model.strip():
                    raise ValueError("Select an installed model.")
                analyze = software_guides.guide if path.endswith("/guide") else table_agent.analyze
                response = {"answer": analyze(payload, lambda messages, structured:
                            self._ask_table_model(model, messages, structured))}
            elif path == "/api/table/solve":
                payload = self._parse_json(self._read_body(2 * MIB), dict)
                question, sheet = payload.get("question"), payload.get("sheet")
                if not isinstance(question, str) or not isinstance(sheet, dict) or not isinstance(sheet.get("name"), str):
                    raise ValueError("Select a worksheet and enter a question.")
                response = {"answer": tabular.solve(sheet, question, payload.get("siblings", []))}
            else:
                response = {"sheets": tabular.import_data(path.rsplit("/", 1)[-1], self._read_body(10 * MIB))}
        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
            return
        except ImportError as exc:
            self._send_json(422, {"error": "Missing table reader: " + str(exc) +
                                  ". For SPSS, install pyreadstat in the Python environment running the server, or export CSV."})
            return
        except Exception as exc:
            self._send_json(422, {"error": str(exc) or "Could not read or calculate this table."})
            return
        self._send_json(200, response)

    def _ask_table_model(self, model, messages, structured):
        payload = {"model": model, "messages": messages, "stream": False,
                   "options": {"temperature": 0,"num_predict": 768}, "truncate": False, "shift": False}
        if LLAMA_CPP_MODE:
            payload = self._llama_chat_request(payload, payload["options"], False)
            route = "/v1/chat/completions"
            payload["max_tokens"] = MODEL_PARAMETERS.get("max_tokens", 768)
            if structured:
                payload["response_format"] = {"type": "json_object", "schema":structured}
        else:
            route = "/api/chat"
            if structured:
                payload["format"] = structured
        request = urllib.request.Request(OLLAMA_HOST + route, data=json.dumps(payload).encode(),
                                         headers=self._engine_headers())
        try:
            with urllib.request.urlopen(request, timeout=600) as reply:
                result = json.load(reply)
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(4096).decode(errors="replace")
            raise ValueError(f"Model returned HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ValueError("Could not reach the selected local inference engine.") from exc
        try:
            content = result["choices"][0]["message"]["content"] if LLAMA_CPP_MODE else result["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("The inference engine returned an incomplete response.") from exc
        if not isinstance(content, str) or not content.strip():
            raise ValueError("The model returned an empty response.")
        return content.strip()

    def do_DELETE(self):
        if not self._check_origin():
            return
        path = urlparse(self.path).path
        if path.startswith("/ollama/"):
            self._proxy_ollama("DELETE")
        else:
            self.send_response(404)
            self._cors_headers()
            self.end_headers()

    # ── Serve HTML ─────────────────────────────────────────────
    def _serve_html(self):
        try:
            with open(HTML_FILE, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self._cors_headers()
            self.end_headers()
            self.wfile.write(content)
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"FastChatUI.html not found.")

    def _serve_static(self, path):
        """Serve the UI's bundled assets, keeping runtime data out of the static routes."""
        directory = os.path.realpath(SCRIPT_DIR)
        vendor_dir = os.path.join(directory, "vendor")
        full_path = os.path.realpath(os.path.join(directory, path.lstrip("/")))
        if not path.startswith("/vendor/") or os.path.dirname(full_path) != vendor_dir:
            self.send_response(404)
            self.end_headers()
            return
        try:
            with open(full_path, "rb") as f:
                content = f.read()
        except OSError:
            self.send_response(404)
            self.end_headers()
            return
        content_type = (
            "text/javascript" if full_path.endswith((".js", ".mjs"))
            else mimetypes.guess_type(full_path)[0] or "application/octet-stream"
        )
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(content)

    # ── Chat Persistence ───────────────────────────────────────
    @staticmethod
    def _engine_headers():
        headers = {"Content-Type": "application/json"}
        if ENGINE_KEY:
            headers["Authorization"] = "Bearer " + ENGINE_KEY
        return headers

    def _get_chats(self):
        with DATA_FILE_LOCK:
            chats, revision = SESSION_CHATS, CHAT_HISTORY_REVISION
        self._send_json(200, chats, etag=revision)

    def _save_chats(self):
        global SESSION_CHATS, CHAT_HISTORY_REVISION
        try:
            chats = self._parse_json(self._read_body(MAX_HISTORY_BYTES), list)
            with DATA_FILE_LOCK:
                expected = self.headers.get("If-Match")
                if expected is not None and expected != CHAT_HISTORY_REVISION:
                    raise RequestError(412, "Chat history changed in another window.")
                SESSION_CHATS = chats
                revision = CHAT_HISTORY_REVISION = f'"{uuid.uuid4().hex}"'
        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
            return
        self._send_json(200, {"ok": True}, etag=revision)

    def _get_settings(self):
        with DATA_FILE_LOCK:
            settings = SESSION_SETTINGS.copy()
        self._send_json(200, settings)

    def _save_settings(self):
        try:
            incoming = self._parse_json(self._read_body(MAX_SETTINGS_BYTES), dict)
            prompt = incoming.get("globalSystemPrompt", "")
            if not isinstance(prompt, str):
                raise RequestError(400, "The default system prompt must be text.")
            with DATA_FILE_LOCK:
                SESSION_SETTINGS["globalSystemPrompt"] = prompt
        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
            return
        self._send_json(200, {"ok": True})

    def _get_stats(self):
        """Return CPU % and RAM % as JSON. Works with no external packages."""
        try:
            cpu, ram = _get_hw_stats()
        except Exception as e:
            self._send_json(500, {"error": str(e)})
            return
        self._send_json(200, {"cpu_percent": cpu, "ram_percent": ram, "has_psutil": HAS_PSUTIL})

    # ── Ollama Proxy ────────────────────────────────────────────
    def _proxy_ollama(self, method):
        route = urlparse(self.path[len("/ollama"):])
        target_path = self.path[len("/ollama"):]
        is_chat = method == "POST" and route.path == "/api/chat"
        is_generation = method == "POST" and route.path == "/api/generate"
        bridge_chat = LLAMA_CPP_MODE and is_chat
        bridge_tags = LLAMA_CPP_MODE and method == "GET" and route.path == "/api/tags"
        if LLAMA_CPP_MODE and not (bridge_chat or bridge_tags):
            self._send_json(404, {"error": "Unknown inference route."})
            return
        headers_sent = False
        bridge_stream = False

        try:
            body = self._read_body(MAX_CHAT_BYTES) or None
            stream = False
            if is_chat or is_generation:
                payload = self._parse_json(body or b"", dict)
                options = payload.get("options")
                if options is None:
                    options = {}
                if not isinstance(options, dict):
                    raise RequestError(400, "Options must be a JSON object.")
                stream = payload.get("stream", True)
                if not isinstance(stream, bool):
                    raise RequestError(400, "Stream must be a boolean.")
                if is_chat:
                    model = payload.get("model")
                    messages = payload.get("messages")
                    if not isinstance(model, str) or not model.strip():
                        raise RequestError(400, "Missing or empty model field.")
                    if not isinstance(messages, list) or not messages:
                        raise RequestError(400, "Missing or empty messages field.")
                    if any(not isinstance(message, dict) for message in messages):
                        raise RequestError(400, "Each message must be a JSON object.")
                if bridge_chat:
                    target_path = "/v1/chat/completions"
                    bridge_stream = stream
                    body = json.dumps(self._llama_chat_request(payload, options, stream)).encode()
            if bridge_tags:
                target_path = "/v1/models"

            headers = self._engine_headers()
            request = urllib.request.Request(OLLAMA_HOST + target_path, data=body,
                                             method=method, headers=headers)

            with urllib.request.urlopen(request, timeout=600) as response:
                if bridge_tags:
                    self._send_json(200, self._llama_models(json.load(response)))
                    return
                if bridge_chat and not bridge_stream:
                    result = json.load(response)
                    choice = result["choices"][0]
                    self._send_json(response.status, self._llama_event(
                        choice["message"], result.get("usage"), choice.get("finish_reason")
                    ))
                    return

                self.send_response(response.status)
                if bridge_stream:
                    self.send_header("Content-Type", "application/x-ndjson")
                else:
                    for header, value in response.getheaders():
                        if header.lower() not in {"transfer-encoding", "connection", "content-length"}:
                            if not header.lower().startswith("access-control-"):
                                self.send_header(header, value)
                self._cors_headers()
                self.end_headers()
                headers_sent = True
                if bridge_stream:
                    self._stream_llama_chat(response)
                else:
                    while True:
                        chunk = response.read1(8192)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        if stream:
                            self.wfile.flush()
        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except urllib.error.HTTPError as exc:
            with exc:
                raw_error = exc.read(64 * 1024).decode("utf-8", errors="replace")
            try:
                detail = json.loads(raw_error).get("error")
                if isinstance(detail, dict):
                    detail = detail.get("message")
            except (ValueError, AttributeError):
                detail = raw_error.strip()
            message = detail if isinstance(detail, str) and detail else f"Inference engine returned HTTP {exc.code}."
            self._send_json(exc.code, {"error": message})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError,
                TypeError, KeyError, IndexError, AttributeError):
            if not headers_sent:
                self._send_json(502, {"error": "Could not get a valid response from the inference engine."})
            elif bridge_stream:
                self._write_llama_event({"error": "The inference engine stream was interrupted."})

    @staticmethod
    def _llama_models(response):
        models = []
        for row in response["data"]:
            name = row.get("id")
            if not isinstance(name, str) or not name:
                continue
            model = {"name": name}
            meta = row.get("meta") or {}
            size = meta.get("size")
            if isinstance(size, int) and size > 0:
                model["size"] = size
            modalities = (row.get("architecture") or {}).get("input_modalities")
            if isinstance(modalities, list):
                model["vision"] = "image" in modalities
            models.append(model)
        return {"models": models}

    @staticmethod
    def _llama_chat_request(payload, options, stream):
        messages = []
        for source in payload["messages"]:
            message = source.copy()
            images = message.pop("images", None)
            if images:
                if not isinstance(images, list):
                    raise RequestError(400, "Message images must be an array.")
                parts = [{"type": "text", "text": message.get("content", "")}]
                for image in images:
                    if not isinstance(image, str) or len(image) < 16:
                        raise RequestError(400, "Invalid image attachment.")
                    try:
                        prefix = base64.b64decode(image[:16], validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise RequestError(400, "Invalid image attachment.") from exc
                    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
                        mime = "image/png"
                    elif prefix.startswith(b"\xff\xd8\xff"):
                        mime = "image/jpeg"
                    elif prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
                        mime = "image/webp"
                    elif prefix.startswith((b"GIF87a", b"GIF89a")):
                        mime = "image/gif"
                    else:
                        raise RequestError(400, "Unsupported image attachment format.")
                    parts.append({"type": "image_url",
                                  "image_url": {"url": f"data:{mime};base64,{image}"}})
                message["content"] = parts
            messages.append(message)
        if MODEL_PROMPT and not any(m.get("role") == "system" for m in messages):
            messages.insert(0, {"role": "system", "content": MODEL_PROMPT})
        request = {
            **{k: MODEL_PARAMETERS[k] for k in ("seed", "top_p", "top_k", "repeat_penalty", "max_tokens") if k in MODEL_PARAMETERS},
            "model": payload["model"],
            "messages": messages,
            "stream": stream,
            "temperature": options.get("temperature", MODEL_PARAMETERS.get("temperature", 0)),
        }
        if stream:
            request["stream_options"] = {"include_usage": True}
        return request

    @staticmethod
    def _llama_event(message, usage=None, finish_reason=None):
        event = {
            "message": {"role": "assistant", "content": message.get("content") or ""},
            "done": finish_reason is not None,
        }
        if finish_reason is not None:
            event["done_reason"] = finish_reason
        if usage:
            for key, field in (("prompt_tokens", "prompt_eval_count"),
                               ("completion_tokens", "eval_count")):
                if key in usage:
                    event[field] = usage[key]
        return event

    def _write_llama_event(self, event):
        self.wfile.write((json.dumps(event) + "\n").encode("utf-8"))
        self.wfile.flush()

    def _stream_llama_chat(self, response):
        finish_reason = None
        usage = None
        # HTTPResponse iteration buffers split TCP chunks until a full SSE line arrives.
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                self._write_llama_event(self._llama_event({}, usage, finish_reason or "stop"))
                return
            event = json.loads(data)
            if event.get("error"):
                error = event["error"]
                self._write_llama_event({"error": error.get("message", str(error))
                                         if isinstance(error, dict) else str(error)})
                return
            usage = event.get("usage") or usage
            for choice in event.get("choices", []):
                finish_reason = choice.get("finish_reason") or finish_reason
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    self._write_llama_event(self._llama_event(delta))
        if finish_reason is not None:
            self._write_llama_event(self._llama_event({}, usage, finish_reason))


class ThreadedHTTPServer(http.server.HTTPServer):
    """Handle each request in a new thread for concurrent streaming."""
    def process_request(self, request, client_address):
        thread = threading.Thread(target=self._handle, args=(request, client_address))
        thread.daemon = True
        thread.start()

    def _handle(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            pass
        finally:
            self.shutdown_request(request)

def serve(port=0, open_browser=True):
    with ThreadedHTTPServer(("127.0.0.1", port), ChatHandler) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(url, flush=True)
        if open_browser:
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    raise SystemExit("Start the application with Windows/start-fast-chat.bat.")
