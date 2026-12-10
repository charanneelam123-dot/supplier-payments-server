"""python -m dashboard [--host 127.0.0.1] [--port 8000]"""
from __future__ import annotations

import argparse

import uvicorn

from .app import create_app


def main() -> None:
    ap = argparse.ArgumentParser(description="Payables dashboard for the invoice bot.")
    ap.add_argument("--host", default="127.0.0.1", help="Default 127.0.0.1 (this computer only)")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()
    print(f"Invoice bot dashboard on http://{a.host}:{a.port}")
    uvicorn.run(create_app(), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
