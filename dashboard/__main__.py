"""python -m dashboard [--host 127.0.0.1] [--port 8000]
python -m dashboard --callback-sheet december [--out output/december/callback_sheet.csv]"""
from __future__ import annotations

import argparse

import uvicorn

from pathlib import Path

from .app import Batches, callback_sheet, create_app, write_callback_csv


def main() -> None:
    ap = argparse.ArgumentParser(description="Payables dashboard for the invoice bot.")
    ap.add_argument("--host", default="127.0.0.1", help="Default 127.0.0.1 (this computer only)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--callback-sheet", metavar="BATCH", help="Write the morning call-back sheet for a batch and exit")
    ap.add_argument("--out", type=Path, help="Where to write the call-back sheet CSV")
    a = ap.parse_args()
    if a.callback_sheet:
        batches = Batches()
        b = batches.get(a.callback_sheet)
        log = batches.saved_log(a.callback_sheet)
        if b is None or log is None:
            raise SystemExit(f"No saved decision log for batch '{a.callback_sheet}'.")
        sheet = callback_sheet(log, b["csv"], batches)
        out = a.out or Path("output") / a.callback_sheet / "callback_sheet.csv"
        write_callback_csv(sheet, out)
        print(f"{len(sheet)} call(s) covering {sum(len(g['invoices']) for g in sheet)} held invoice(s) -> {out}")
        return
    print(f"Invoice bot dashboard on http://{a.host}:{a.port}")
    uvicorn.run(create_app(), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
