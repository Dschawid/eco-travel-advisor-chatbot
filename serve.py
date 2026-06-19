"""Single-process supervisor + same-origin reverse proxy.

Entrypoint for the all-in-one container. HuggingFace Spaces gives one container
and one public port, so everything has to sit behind a single door. Also the
shared engine behind run_local.py, keeping the proxy logic in one place.

What it does:
  * launches the action server (:5055), dialogue engine (:5005) and support
    relay (:5056) as child processes — all on localhost inside the container,
  * serves both UIs on $PORT (default 7860) and reverse-proxies /rasa/* and
    /relay/* to them, so the browser only ever talks to one origin (no CORS,
    works behind the Spaces HTTPS endpoint),
  * injects runtime config (relative API roots + OpenCage key) into the HTML so
    the pages are origin-agnostic.
"""

import http.server
import os
import signal
import socketserver
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
FRONTEND_DIR = ROOT / "frontend"

# Internal service ports — never exposed; only the frontend port is public.
RASA_PORT = 5005
ACTIONS_PORT = 5055
RELAY_PORT = 5056

PROXY_TARGETS = {
    "/rasa/": f"http://127.0.0.1:{RASA_PORT}/",
    "/relay/": f"http://127.0.0.1:{RELAY_PORT}/",
}


def load_dotenv(path: Path) -> None:
    """Read .env into the environment, no python-dotenv dependency. In Spaces
    secrets arrive as real env vars, so a missing .env is fine — setdefault
    means real env vars always win."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def _config_script() -> bytes:
    """The runtime config every page needs: relative API roots (origin-agnostic)
    plus the OpenCage key for in-browser geocoding."""
    opencage = os.environ.get("OPENCAGE_API_KEY", "")
    js = (
        "<script>"
        "window.RASA_URL='/rasa';"
        "window.SUPPORT_URL='/relay';"
        f"window.OPENCAGE_KEY='{opencage}';"
        "</script>"
    )
    return js.encode("utf-8")


class Handler(http.server.SimpleHTTPRequestHandler):
    """Static file server for ./frontend that also injects the config script
    into HTML and reverse-proxies the /rasa and /relay prefixes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_DIR), **kwargs)

    def log_message(self, *args):  # silence the default per-request noise
        pass

    def _proxy_prefix(self):
        for prefix in PROXY_TARGETS:
            if self.path.startswith(prefix):
                return prefix
        return None

    def _forward(self, prefix: str):
        target = PROXY_TARGETS[prefix] + self.path[len(prefix):]
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else None
        req = urllib.request.Request(target, data=body, method=self.command)
        ctype = self.headers.get("Content-Type")
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            self.send_response(exc.code)
            self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except urllib.error.URLError as exc:
            # The dialogue engine takes ~20-30s to load — until then /rasa 502s.
            msg = f'{{"error":"upstream not ready: {exc.reason}"}}'.encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    def do_POST(self):
        prefix = self._proxy_prefix()
        if prefix:
            self._forward(prefix)
        else:
            self.send_error(405, "POST only supported on /rasa and /relay")

    def do_GET(self):
        prefix = self._proxy_prefix()
        if prefix:
            self._forward(prefix)
            return
        path = self.path.split("?", 1)[0]
        if path in ("/", ""):
            path = "/index.html"
        if path.endswith(".html"):
            self._serve_html(path.lstrip("/"))
        else:
            super().do_GET()

    def _serve_html(self, name: str):
        file = FRONTEND_DIR / name
        if not file.exists():
            self.send_error(404)
            return
        html = file.read_bytes()
        marker = b"<head>"
        if marker in html:
            html = html.replace(marker, marker + b"\n" + _config_script(), 1)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_frontend(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def launch_backends(py: str = None) -> list:
    """Start the three rasa-family services as children. They share localhost
    in the container, so endpoints.yml (localhost:5055) and the relay default
    (localhost:5056) are already correct — no overrides needed."""
    py = py or sys.executable
    specs = [
        ([py, "-m", "rasa", "run", "actions", "--port", str(ACTIONS_PORT)], "action server"),
        ([py, "-m", "rasa", "run", "--enable-api", "--cors", "*", "--port", str(RASA_PORT)], "dialogue engine"),
        ([py, "-m", "support.relay"], "support relay"),
    ]
    procs = []
    for args, name in specs:
        print(f"  ▸ starting {name}: {' '.join(args)}", flush=True)
        procs.append(subprocess.Popen(args, cwd=str(ROOT)))
    return procs


def main() -> int:
    load_dotenv(ROOT / ".env")
    port = int(os.environ.get("PORT", "7860"))

    print("🌿 Eco-Travel Advisor — starting all-in-one container…", flush=True)
    procs = launch_backends()
    start_frontend(port)
    print(f"\n  ▸ frontend + proxy listening on :{port}", flush=True)
    print("  (The dialogue engine needs ~20-30s to load its model before /rasa responds.)\n", flush=True)

    stop = threading.Event()
    # Containers stop with SIGTERM; a local Ctrl+C sends SIGINT. Handle both.
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        stop.wait()
    finally:
        print("\n🌿 Shutting down…", flush=True)
        for p in procs:
            p.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
