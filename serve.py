"""Run WorkTap with Waitress, a production WSGI server that also works on Windows.

    python serve.py            # listens on HOST:PORT (default 127.0.0.1:8000)

Put it behind a reverse proxy that terminates HTTPS (Caddy, nginx, IIS) and set
TRUST_PROXY_HOPS=1 and FORCE_HTTPS=1. Never use `python app.py` (Flask's
development server) for real users.
"""

import os

from waitress import serve

from wsgi import app

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    threads = int(os.environ.get("WAITRESS_THREADS", "8"))
    print(f"WorkTap serving on http://{host}:{port} with {threads} threads")
    serve(app, host=host, port=port, threads=threads)
