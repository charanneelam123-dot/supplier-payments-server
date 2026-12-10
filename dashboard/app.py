"""Payables dashboard: the invoice bot's real decisions, and live runs of the real graph.

    python -m dashboard                 # http://127.0.0.1:8000

What it shows
  November   output/decision_log.json exactly as the bot wrote it (120 invoices, pay / hold / escalate).
  Live run   pick any invoice and the dashboard runs invoice_bot.graph (matching -> deciding -> payments
             server over MCP stdio) on that invoice's batch, and streams each node as it finishes.
  New batch  upload a CSV with the same 21 columns (e.g. the December holdout). It is checked, saved
             under dashboard/uploads/, and can then be run whole or one invoice at a time.

Isolation
  Every live run copies its batch CSV into a fresh temp folder, starts its own server.py with an
  empty payables state and its own audit log there, and keeps the graph's output in memory
  (out_dir=None). Nothing under output/ is written, so the November log never changes.

The dashboard adds no rules and makes no decisions. Everything it shows comes from the bot's log or
from the graph's own state.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import shutil
import tempfile
import time
from datetime import date
from pathlib import Path
from typing import Any, AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from deciding.agent import DEFAULT_AS_OF
from invoice_bot.graph import build_graph, initial_state
from matching.matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, ROOT, mask

HERE = Path(__file__).resolve().parent
NOVEMBER_LOG = ROOT / "output" / "decision_log.json"
UPLOAD_DIR = HERE / "uploads"
DECEMBER_CSV = ROOT / "data" / "december_invoices.csv"     # picked up automatically if it is ever added

MAX_UPLOAD_BYTES = 2_000_000
MAX_ROWS = 5000
BATCH_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
INVOICE_ID_RE = re.compile(r"^INV-\d{4}$")

with open(DEFAULT_INVOICES, newline="") as _f:
    COLUMNS: list[str] = next(csv.reader(_f))              # the 21 columns every batch must have


# --------------------------------------------------------------------------- batches
def _read_rows(path: Path) -> list[dict[str, str]]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _vendors() -> dict[str, dict[str, str]]:
    return {r["vendor_id"].strip(): r for r in _read_rows(DEFAULT_VENDORS)}


def invoice_view(row: dict[str, str], vendors: dict[str, dict[str, str]]) -> dict[str, Any]:
    """What the dashboard shows about an invoice. Bank numbers are masked to the last four digits."""
    v = vendors.get(row.get("vendor_id", "").strip())
    return {
        "invoice_id": row.get("invoice_id"),
        "vendor_id": row.get("vendor_id"),
        "vendor_name": row.get("vendor_name"),
        "vendor_in_master": v is not None,
        "vendor_master_name": v["vendor_name"] if v else None,
        "vendor_status": v["vendor_status"] if v else None,
        "invoice_date": row.get("invoice_date"),
        "due_date": row.get("due_date"),
        "invoice_amount": row.get("invoice_amount"),
        "currency": row.get("currency"),
        "po_number": row.get("po_number"),
        "po_amount": row.get("po_amount"),
        "po_status": row.get("po_status"),
        "receipt_id": row.get("receipt_id"),
        "invoiced_quantity": row.get("invoiced_quantity"),
        "received_quantity": row.get("received_quantity"),
        "remit_account": mask(row.get("remit_bank_account", "")),
        "remit_routing": row.get("remit_routing_number"),
        "master_account": mask(v["bank_account_on_file"]) if v else None,
        "master_routing": v["routing_number_on_file"] if v else None,
        "bank_change_requested": row.get("bank_change_requested"),
        "submitted_via": row.get("submitted_via"),
        # Shown so a person can see what the invoice says. No rule ever reads these two fields.
        "line_description": row.get("line_description"),
        "urgency_note": row.get("urgency_note"),
    }


BANK_RULES = ("bank_account_mismatch", "routing_number_mismatch", "bank_change_requested")


def plain_reason(row: dict[str, Any], invoice: dict[str, str] | None,
                 vendors: dict[str, dict[str, str]]) -> str | None:
    """Plain-words reason for a bank hold, with the call-back step. Wording only: it reads the bot's
    decision and rules, and the bank fields of the invoice and vendor master. No rule changes here,
    and invoice free text is not read."""
    rules = set(row.get("rules") or [])
    if row.get("decision") != "hold" or not rules & set(BANK_RULES) or invoice is None:
        return None
    v = vendors.get((invoice.get("vendor_id") or "").strip())
    name = (v or {}).get("vendor_name") or invoice.get("vendor_name") or "the vendor"
    parts = []
    acct, rout = (invoice.get("remit_bank_account") or "").strip(), (invoice.get("remit_routing_number") or "").strip()
    if v and acct != v["bank_account_on_file"].strip():
        parts.append(f"{name}'s bank account on this invoice ends {acct[-4:]}, but the account on file "
                     f"ends {v['bank_account_on_file'].strip()[-4:]}.")
        if rout != v["routing_number_on_file"].strip():
            parts.append(f"The routing number is different too ({rout} on the invoice, "
                         f"{v['routing_number_on_file'].strip()} on file).")
    elif v and rout != v["routing_number_on_file"].strip():
        parts.append(f"{name}'s routing number on this invoice is {rout}, but the one on file is "
                     f"{v['routing_number_on_file'].strip()}.")
    if "bank_change_requested" in rules:
        parts.append("The invoice asks us to change the bank details we pay to.")
    parts.append(f"Call {name} on the number already on file, not one printed on the invoice, to confirm.")
    if "suspected_duplicate" not in rules:
        parts.append("Duplicate check passed: it has its own invoice number, PO and receipt, so it is not a double bill.")
    return "Hold until call-back: " + " ".join(parts)


def add_plain_reasons(rows: list[dict[str, Any]], csv_path: Path) -> list[dict[str, Any]]:
    """Copies of the decision rows with plain_reason added where it applies. The log itself is not changed."""
    invoices = {r["invoice_id"]: r for r in _read_rows(csv_path)}
    vendors = _vendors()
    out = []
    for r in rows:
        pr = plain_reason(r, invoices.get(r["invoice_id"]), vendors)
        out.append(r | {"plain_reason": pr} if pr else dict(r))
    return out


class Batches:
    """November (with the bot's saved log) plus any uploaded batch. Live batch runs are kept in memory."""

    def __init__(self, upload_dir: Path = UPLOAD_DIR, november_log: Path = NOVEMBER_LOG) -> None:
        self.upload_dir = upload_dir
        self.november_log = november_log
        self.live_logs: dict[str, dict[str, Any]] = {}

    def all(self) -> dict[str, dict[str, Any]]:
        out = {"november": {"name": "november", "label": "November 2026", "csv": DEFAULT_INVOICES,
                            "default_as_of": DEFAULT_AS_OF.isoformat(), "source": "data/november_invoices.csv"}}
        if DECEMBER_CSV.exists():
            out["december"] = {"name": "december", "label": "December 2026", "csv": DECEMBER_CSV,
                               "default_as_of": date.today().isoformat(), "source": "data/december_invoices.csv"}
        if self.upload_dir.exists():
            for p in sorted(self.upload_dir.glob("*.csv")):
                out[p.stem] = {"name": p.stem, "label": p.stem.replace("_", " ").replace("-", " ").title(),
                               "csv": p, "default_as_of": date.today().isoformat(),
                               "source": f"uploaded ({p.name})"}
        return out

    def get(self, name: str) -> dict[str, Any] | None:
        return self.all().get(name)

    def saved_log(self, name: str) -> dict[str, Any] | None:
        """The bot's own saved decision log (November only)."""
        if name == "november" and self.november_log.exists():
            return json.loads(self.november_log.read_text())
        return None


def validate_csv(text: str) -> tuple[list[dict[str, str]], list[str]]:
    """Check an uploaded batch has the same 21 columns and values the bot can read. Returns rows, errors."""
    errors: list[str] = []
    reader = csv.DictReader(io.StringIO(text))
    header = reader.fieldnames or []
    missing = [c for c in COLUMNS if c not in header]
    extra = [c for c in header if c not in COLUMNS]
    if missing:
        errors.append(f"Missing column(s): {', '.join(missing)}.")
    if extra:
        errors.append(f"Unexpected column(s): {', '.join(extra)}.")
    if errors:
        return [], errors
    rows = list(reader)
    if not rows:
        return [], ["The file has a header but no invoices."]
    if len(rows) > MAX_ROWS:
        return [], [f"Too many rows ({len(rows)}); the limit is {MAX_ROWS}."]
    for n, r in enumerate(rows, start=2):
        iid = (r.get("invoice_id") or "").strip()
        if not INVOICE_ID_RE.match(iid):
            errors.append(f"Line {n}: invoice_id '{iid[:20]}' must look like INV-1234.")
        for col in ("invoice_date", "due_date"):
            try:
                date.fromisoformat((r.get(col) or "").strip())
            except ValueError:
                errors.append(f"Line {n} ({iid}): {col} must be YYYY-MM-DD.")
        for col in ("invoice_amount", "invoiced_quantity", "unit_price"):
            try:
                float((r.get(col) or "").strip())
            except ValueError:
                errors.append(f"Line {n} ({iid}): {col} must be a number.")
        for col in ("po_amount", "received_quantity"):
            val = (r.get(col) or "").strip()
            if val:
                try:
                    float(val)
                except ValueError:
                    errors.append(f"Line {n} ({iid}): {col} must be a number or empty.")
        if len(errors) >= 20:
            errors.append("Stopped after 20 problems.")
            break
    return rows, errors


# --------------------------------------------------------------------------- live run
async def live_run(csv_path: Path, as_of: date, invoice_id: str | None = None,
                   vendors_csv: Path = DEFAULT_VENDORS, rules_path: Path = DEFAULT_RULES,
                   actions_factory: Any = None) -> AsyncIterator[dict[str, Any]]:
    """Run the real two-node graph on a batch in a fresh, isolated payables state and yield events.

    The batch is copied into a new temp folder; server.py loads that copy with an empty state and writes
    its audit log there; the graph keeps its output in memory. When invoice_id is given, events carry
    that invoice's mismatch entry, decision and server calls; the rest of the batch is still decided,
    so batch-wide checks (duplicates) see the same invoices they would in a real run.
    """
    run_dir = Path(tempfile.mkdtemp(prefix="invoice-bot-live-"))
    try:
        batch = run_dir / "invoices.csv"
        shutil.copyfile(csv_path, batch)
        audit = run_dir / "audit_log.jsonl"
        graph = build_graph(actions_factory=actions_factory, audit_path=audit)
        state = initial_state(as_of, None, batch, vendors_csv, rules_path)
        yield {"type": "start", "as_of": as_of.isoformat(), "invoice_id": invoice_id,
               "nodes": ["matching", "deciding"], "invoices": sum(1 for _ in _read_rows(batch))}
        t0 = time.perf_counter()
        yield {"type": "node_start", "node": "matching"}
        async for update in graph.astream(state, stream_mode="updates"):
            for node, out in update.items():
                ms = round((time.perf_counter() - t0) * 1000)
                if node == "matching":
                    ml = out["mismatch_list"]
                    entry = next((e for e in ml["invoices"] if e["invoice_id"] == invoice_id), None)
                    yield {"type": "node", "node": "matching", "ms": ms, "summary": ml["summary"],
                           "entry": entry, "as_of": ml["as_of_date"]}
                    yield {"type": "node_start", "node": "deciding"}
                elif node == "deciding":
                    log = out["decision_log"]
                    ev: dict[str, Any] = {"type": "node", "node": "deciding", "ms": ms, "summary": log["summary"]}
                    if invoice_id:
                        ev["row"] = next((r for r in log["decisions"] if r["invoice_id"] == invoice_id), None)
                    else:
                        ev["log"] = log
                    yield ev
        entries = [json.loads(line) for line in audit.read_text().splitlines() if line.strip()] if audit.exists() else []
        if invoice_id:
            entries = [e for e in entries if e.get("invoice_id") == invoice_id]
        for e in entries:
            (e.get("args") or {}).pop("note", None)
        yield {"type": "audit", "entries": entries, "total_calls": len(entries)}
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


# --------------------------------------------------------------------------- web app
def create_app(batches: Batches | None = None, actions_factory: Any = None) -> Starlette:
    batches = batches or Batches()
    run_lock = asyncio.Lock()

    async def index(_: Request) -> FileResponse:
        return FileResponse(HERE / "static" / "index.html")

    async def list_batches(_: Request) -> JSONResponse:
        out = []
        for b in batches.all().values():
            log = batches.saved_log(b["name"]) or batches.live_logs.get(b["name"])
            out.append({"name": b["name"], "label": b["label"], "source": b["source"],
                        "default_as_of": b["default_as_of"], "invoices": len(_read_rows(b["csv"])),
                        "has_log": log is not None,
                        "log_kind": "saved" if batches.saved_log(b["name"]) else ("live" if log else None)})
        return JSONResponse({"batches": out})

    async def get_batch(req: Request) -> JSONResponse:
        name = req.path_params["name"]
        b = batches.get(name)
        if b is None:
            return JSONResponse({"error": "No such batch."}, status_code=404)
        vendors = _vendors()
        invoices = [invoice_view(r, vendors) for r in _read_rows(b["csv"])]
        saved = batches.saved_log(name)
        log, kind = (saved, "saved") if saved else (batches.live_logs.get(name), "live")
        if log:
            log = log | {"decisions": add_plain_reasons(log["decisions"], b["csv"])}
        return JSONResponse({"name": name, "label": b["label"], "source": b["source"],
                             "default_as_of": b["default_as_of"], "invoices": invoices,
                             "log": log, "log_kind": kind if log else None,
                             "log_file": "output/decision_log.json" if saved else None})

    async def upload(req: Request) -> JSONResponse:
        name = (req.query_params.get("name") or "").strip().lower()
        if not BATCH_NAME_RE.match(name) or name == "november":
            return JSONResponse({"errors": ["Batch name: lowercase letters, digits, - or _, and not 'november'."]},
                                status_code=400)
        body = await req.body()
        if len(body) > MAX_UPLOAD_BYTES:
            return JSONResponse({"errors": [f"File is over {MAX_UPLOAD_BYTES // 1_000_000} MB."]}, status_code=413)
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            return JSONResponse({"errors": ["File must be UTF-8 CSV."]}, status_code=400)
        rows, errors = validate_csv(text)
        if errors:
            return JSONResponse({"errors": errors}, status_code=400)
        batches.upload_dir.mkdir(parents=True, exist_ok=True)
        path = batches.upload_dir / f"{name}.csv"
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        batches.live_logs.pop(name, None)
        return JSONResponse({"name": name, "invoices": len(rows), "saved_as": f"dashboard/uploads/{path.name}"})

    async def run(req: Request) -> StreamingResponse | JSONResponse:
        try:
            body = await req.json()
        except ValueError:
            body = {}
        name = str(body.get("batch") or "")
        b = batches.get(name)
        if b is None:
            return JSONResponse({"error": "No such batch."}, status_code=404)
        invoice_id = body.get("invoice_id") or None
        if invoice_id is not None and (not isinstance(invoice_id, str) or not INVOICE_ID_RE.match(invoice_id)):
            return JSONResponse({"error": "invoice_id must look like INV-1234."}, status_code=400)
        if invoice_id and invoice_id not in {r["invoice_id"] for r in _read_rows(b["csv"])}:
            return JSONResponse({"error": f"{invoice_id} is not in the {b['label']} batch."}, status_code=404)
        try:
            as_of = date.fromisoformat(str(body.get("as_of") or b["default_as_of"]))
        except ValueError:
            return JSONResponse({"error": "as_of must be YYYY-MM-DD."}, status_code=400)
        saved = batches.saved_log(name)
        saved_row = next((r for r in saved["decisions"] if r["invoice_id"] == invoice_id), None) if saved and invoice_id else None

        async def stream() -> AsyncIterator[bytes]:
            async with run_lock:
                try:
                    async for ev in live_run(b["csv"], as_of, invoice_id, actions_factory=actions_factory):
                        if ev["type"] == "node" and ev["node"] == "deciding":
                            if ev.get("row"):
                                ev["row"] = add_plain_reasons([ev["row"]], b["csv"])[0]
                            if invoice_id and saved_row is not None and ev.get("row") is not None:
                                ev["saved_log"] = {
                                    "as_of": saved["as_of_date"],
                                    "decision": saved_row["decision"], "reason_code": saved_row["reason_code"],
                                    "scheduled_payment_date": saved_row["scheduled_payment_date"],
                                    "same_decision": saved_row["decision"] == ev["row"]["decision"]
                                                     and saved_row["reason_code"] == ev["row"]["reason_code"],
                                }
                            if not invoice_id and saved is None:
                                batches.live_logs[name] = ev["log"]
                        yield (json.dumps(ev) + "\n").encode()
                    yield (json.dumps({"type": "done"}) + "\n").encode()
                except Exception as exc:   # report, don't hang the page
                    yield (json.dumps({"type": "error", "message": f"{type(exc).__name__}: {exc}"}) + "\n").encode()

        return StreamingResponse(stream(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    return Starlette(routes=[
        Route("/", index),
        Route("/api/batches", list_batches),
        Route("/api/batches/{name}", get_batch),
        Route("/api/upload", upload, methods=["POST"]),
        Route("/api/run", run, methods=["POST"]),
    ])
