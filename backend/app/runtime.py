"""Start-up settings shared by both processes: the API (app/main.py) and the worker (app/worker.py)."""

import logging
from pathlib import Path

from dotenv import load_dotenv

_configured = False


def configure() -> None:
    global _configured
    if _configured:
        return
    # INFO and above reach the container logs (Python's default shows only warnings).
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per outbound request is too noisy
    # Secrets (API keys) live in backend/.env, which git ignores. Real environment
    # variables win over the file, so the server's settings take priority.
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    _configured = True
