"""One-command local launcher for the whole Eco-Travel stack.

Boots everything the bot needs and optionally opens a single ngrok tunnel for
handing a URL to a remote tester. The heavy lifting — services and the
same-origin reverse proxy — lives in serve.py (also the container entrypoint);
this just wraps it with a dev-friendly port and the ngrok bit.

  * action server      — rasa run actions            (:5055, internal)
  * dialogue engine    — rasa run --enable-api        (:5005, internal)
  * live-support relay — Flask                        (:5056, internal)
  * frontend + proxy   — this process                 (:3000, the only door in)

Usage:
    python run_local.py            # localhost only
    # set NGROK_AUTHTOKEN in .env first to also get a shareable public URL

Prerequisites (in a Python 3.10 venv — Rasa 3.6 won't install on 3.11+):
    pip install rasa==3.6.20 rasa-sdk==3.6.2 requests pytest flask flask-cors
    python -m spacy download en_core_web_md
    pip install pyngrok      # only if you want the public tunnel
    rasa train               # once, so models/ exists
"""

import os
import signal
import threading

import serve

FRONTEND_PORT = 3000


def main() -> int:
    serve.load_dotenv(serve.ROOT / ".env")

    print("🌿 Booting the Eco-Travel Advisor stack…")
    procs = serve.launch_backends()
    serve.start_frontend(FRONTEND_PORT)
    print(f"\n  ▸ frontend + proxy on http://localhost:{FRONTEND_PORT}")

    public_url = None
    token = os.environ.get("NGROK_AUTHTOKEN", "").strip()
    if token:
        try:
            from pyngrok import conf, ngrok
            conf.get_default().auth_token = token
            public_url = ngrok.connect(FRONTEND_PORT, "http").public_url
        except ImportError:
            print("  ! NGROK_AUTHTOKEN is set but pyngrok isn't installed — "
                  "run 'pip install pyngrok' for a public URL. Continuing on localhost.")
        except Exception as exc:  # noqa: BLE001
            print(f"  ! ngrok tunnel failed ({exc}). Continuing on localhost.")

    base = public_url if public_url else f"http://localhost:{FRONTEND_PORT}"
    print("\n" + "=" * 64)
    print(f"  Traveller chat : {base}/")
    print(f"  Support console: {base}/agent.html")
    print("=" * 64)
    print("\n(The dialogue engine takes ~20–30s to load the model. Ctrl+C to stop.)\n")

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        stop.wait()
    finally:
        print("\n🌿 Shutting down…")
        for p in procs:
            p.terminate()
        try:
            from pyngrok import ngrok
            ngrok.kill()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
