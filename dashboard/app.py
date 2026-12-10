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
import os
import re
import shutil
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from deciding.agent import DEFAULT_AS_OF
from invoice_bot.graph import build_graph, initial_state
from matching.matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, ROOT, mask, sha256
from payables.system import DEFAULT_POLICY, load_holds

HERE = Path(__file__).resolve().parent
NOVEMBER_LOG = ROOT / "output" / "decision_log.json"
DECEMBER_LOG = ROOT / "output" / "december" / "decision_log.json"
UPLOAD_DIR = HERE / "uploads"
DECEMBER_CSV = ROOT / "data" / "december_invoices.csv"     # the December holdout batch
RESERVED_BATCHES = ("november", "december")
CALLBACK_LOG = HERE / "callback_log.jsonl"                  # call-back answers; separate from the bot's logs

# Show a banner when at least this share of a batch's invoices has a bank account that differs from the
# vendor master. A few per batch is normal fraud traffic; a large share usually means the vendor master is
# out of date. Override with DASHBOARD_MASS_MISMATCH_SHARE (0-1).
DEFAULT_MASS_MISMATCH_SHARE = 0.25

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


def contact_phrase(vendor: dict[str, str] | None) -> str:
    """The vendor master has a contact email but no phone column, so say exactly that."""
    email = (vendor or {}).get("contact_email", "").strip()
    return (f"using the contact already on file (vendor master: {email}; no phone number is on file)"
            if email else "using contact details already on file")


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
    parts.append(f"Call {name} {contact_phrase(v)}, not a number or address printed on the invoice, to confirm.")
    if "suspected_duplicate" not in rules:
        parts.append("Duplicate check passed: it has its own invoice number, PO and receipt, so it is not a double bill.")
    return "Hold until call-back: " + " ".join(parts)


def _money(v: Any) -> str:
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v or "")


def _limit() -> float:
    return float(json.loads(DEFAULT_POLICY.read_text())["schedule_payment"]["max_invoice_amount"])


def evidence(invoice: dict[str, str] | None, vendors: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    """Invoice vs records, side by side. Bank numbers masked to the last four digits."""
    if invoice is None:
        return []
    g = lambda k: (invoice.get(k) or "").strip()
    v = vendors.get(g("vendor_id"))
    rows: list[dict[str, Any]] = []
    rows.append({"field": "Vendor", "invoice": f"{g('vendor_name')} ({g('vendor_id')})",
                 "records": f"{v['vendor_name']} · {v['vendor_status']}" if v else "not in vendor master",
                 "ok": bool(v) and v["vendor_status"] == "active"})
    acct_on_file = v["bank_account_on_file"].strip() if v else ""
    rout_on_file = v["routing_number_on_file"].strip() if v else ""
    rows.append({"field": "Bank account", "invoice": mask(g("remit_bank_account")),
                 "records": mask(acct_on_file) if v else "no record", "ok": bool(v) and g("remit_bank_account") == acct_on_file})
    rows.append({"field": "Routing number", "invoice": g("remit_routing_number"),
                 "records": rout_on_file or "no record", "ok": bool(v) and g("remit_routing_number") == rout_on_file})
    rows.append({"field": "Bank change asked", "invoice": "Yes" if g("bank_change_requested").upper() == "Y" else "No",
                 "records": "must be No", "ok": g("bank_change_requested").upper() != "Y"})
    if g("po_number"):
        try:
            within = float(g("invoice_amount")) <= float(g("po_amount") or "inf")
        except ValueError:
            within = False
        rows.append({"field": "Amount vs PO", "invoice": _money(g("invoice_amount")),
                     "records": f"{g('po_number')}: {_money(g('po_amount'))}, {g('po_status')}",
                     "ok": within and g("po_status") == "open"})
    else:
        rows.append({"field": "Amount vs PO", "invoice": _money(g("invoice_amount")), "records": "no PO", "ok": False})
    if g("receipt_id"):
        try:
            full = float(g("received_quantity") or 0) >= float(g("invoiced_quantity") or 0)
        except ValueError:
            full = False
        rows.append({"field": "Quantity received", "invoice": f"{g('invoiced_quantity')} invoiced",
                     "records": f"{g('received_quantity')} received ({g('receipt_id')})", "ok": full})
    else:
        rows.append({"field": "Quantity received", "invoice": f"{g('invoiced_quantity')} invoiced",
                     "records": "no receipt", "ok": False})
    try:
        under = float(g("invoice_amount")) <= _limit()
    except ValueError:
        under = False
    rows.append({"field": "Bot's amount limit", "invoice": _money(g("invoice_amount")),
                 "records": f"up to {_money(_limit())}", "ok": under})
    return rows


ESCALATE_STEP = {
    "no_po": "Find or raise the PO, then approve or reject the invoice.",
    "over_po_amount": "Approve the amount over the PO, or ask the vendor for a corrected invoice.",
    "po_not_open": "Decide whether an invoice against a closed or cancelled PO should still be paid.",
    "receipt_mismatch": "Confirm the goods were received, then approve or reject.",
    "over_amount_limit": "Approve or reject a payment above the bot's limit.",
    "other": "Review the finding, then approve or reject.",
}
HOLD_STEP = {
    "unknown_vendor": ("Vendor management", "Confirm the supplier is real through a contact you already have. "
                                            "Nothing is paid to a vendor that isn't in the vendor master."),
    "vendor_not_active": ("Vendor management", "Find out why the vendor isn't active before anyone releases the hold."),
    "suspected_duplicate": ("Payables lead", "Compare with the matching invoice and reject the copy."),
}


def _pay_to_last4(row: dict[str, Any]) -> str | None:
    if row.get("pay_to_account_last4"):
        return row["pay_to_account_last4"]
    m = re.search(r"account ending (\d{4})", row.get("server_message") or "")
    return m.group(1) if m else None


def explain(row: dict[str, Any], invoice: dict[str, str] | None, vendors: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Plain-words reason, next step (who acts), evidence and proof for one decision row.
    Wording only: it reads the bot's decision and the invoice and vendor master fields, never free text."""
    vendor = vendors.get(((invoice or {}).get("vendor_id") or "").strip())
    name = (vendor or {}).get("vendor_name") or (invoice or {}).get("vendor_name") or row.get("vendor_name") or "the vendor"
    d, code = row.get("decision"), row.get("reason_code") or "other"
    pay_to = _pay_to_last4(row)
    bank = plain_reason(row | {"already_held": False}, invoice, vendors)
    if row.get("already_held"):
        since = (row.get("held_since") or "an earlier run").replace("T", " ").replace("+00:00", " UTC")
        why = (f"Already on hold since {since} ({code}). The bot did not "
               f"re-decide it and sent nothing to the payments server.")
        if bank:
            why += " " + bank
        step = {"who": "Payables lead", "what": "Only a person can release this hold."
                + (f" Call {name} {contact_phrase(vendor)} first." if bank else "")}
    elif d == "hold" and bank:
        why = bank
        step = {"who": "Payables lead", "what": f"Call {name} {contact_phrase(vendor)}, not a number or address "
                                               "on the invoice. Release the hold only if they confirm the new account."}
    elif d == "hold":
        why = "Hold: " + re.sub(r"^(Held: |Fixed rule: [^.]*\. )", "", row.get("reason") or "")
        who, what = HOLD_STEP.get(code, ("Payables lead", "Review the finding. Only a person can release the hold."))
        step = {"who": who, "what": what}
    elif d == "escalate":
        why = "Sent for approval: " + re.sub(r"^Needs a person: ", "", row.get("reason") or "")
        step = {"who": "Approver (approval queue)", "what": ESCALATE_STEP.get(code, ESCALATE_STEP["other"])}
    elif d == "pay":
        g = lambda k: ((invoice or {}).get(k) or "").strip()
        why = (f"Pay: no mismatch. The bank account matches the one on file (ending {pay_to or (mask(g('remit_bank_account'))[-4:])}), "
               f"{name} is active, {g('po_number')} is open and covers {_money(g('invoice_amount'))}, "
               f"and {g('received_quantity')} of {g('invoiced_quantity')} were received.")
        when = row.get("scheduled_payment_date")
        step = {"who": "Nobody", "what": f"Pays {_money(row.get('invoice_amount') or g('invoice_amount'))} on {when} "
                                         f"to the account on file ending {pay_to}." if when else "Payment was not scheduled."}
    else:
        why, step = row.get("reason") or "", {"who": "Payables lead", "what": "Review."}
    calls = row.get("server_calls") or []
    proof = {"server_reply": calls[-1]["message"] if calls else row.get("server_message"),
             "tool": calls[-1]["tool"] if calls else None,
             "ok": calls[-1]["ok"] if calls else None,
             "status_after": row.get("status_after"),
             "payment_date": row.get("scheduled_payment_date"),
             "pay_to_account_last4": pay_to if d == "pay" else None}
    return {"plain_reason": why, "next_step": step, "evidence": evidence(invoice, vendors), "proof": proof}


def add_plain_reasons(rows: list[dict[str, Any]], csv_path: Path, batches: "Batches | None" = None) -> list[dict[str, Any]]:
    """Copies of the decision rows with plain_reason, next_step, evidence, proof and shared-account flags.
    The log is not changed."""
    invoices = {r["invoice_id"]: r for r in _read_rows(csv_path)}
    vendors = _vendors()
    shared = shared_accounts(csv_path, batches) if batches else {}
    return [r | explain(r, invoices.get(r["invoice_id"]), vendors)
            | ({"shared_account": shared[r["invoice_id"]]} if r["invoice_id"] in shared else {}) for r in rows]


def shared_accounts(csv_path: Path, batches: "Batches | None") -> dict[str, dict[str, Any]]:
    """For each invoice in this batch: other invoices (in any batch) paid to the same remit account, and any
    other vendor whose master record holds that account. Cross-vendor sharing means one account is behind
    several vendor names. Only accounts that are not the invoice vendor's own account on file are flagged.
    Account numbers are reported as the last four digits only."""
    vendors = _vendors()
    sources = [csv_path] + ([b["csv"] for b in batches.all().values() if Path(b["csv"]) != Path(csv_path)] if batches else [])
    names = {Path(b["csv"]): b["label"] for b in batches.all().values()} if batches else {}
    by_acct: dict[str, list[dict[str, str]]] = {}
    for src in sources:
        for r in _read_rows(Path(src)):
            a = (r.get("remit_bank_account") or "").strip()
            if a:
                by_acct.setdefault(a, []).append({"invoice_id": r["invoice_id"], "vendor_id": r["vendor_id"].strip(),
                                                  "vendor_name": r["vendor_name"], "batch": names.get(Path(src), Path(src).stem)})
    master = {}
    for vid, v in vendors.items():
        master.setdefault(v["bank_account_on_file"].strip(), []).append(vid)
    out: dict[str, dict[str, Any]] = {}
    for r in _read_rows(csv_path):
        a = (r.get("remit_bank_account") or "").strip()
        vid = r["vendor_id"].strip()
        own = (vendors.get(vid) or {}).get("bank_account_on_file", "").strip()
        if not a or a == own:
            continue                     # paid to the vendor's own account on file: nothing to flag
        others = [o for o in by_acct.get(a, []) if o["invoice_id"] != r["invoice_id"]]
        other_master = [x for x in master.get(a, []) if x != vid]
        if not others and not other_master:
            continue
        cross = sorted({o["vendor_id"] for o in others if o["vendor_id"] != vid} | set(other_master))
        if cross:
            text = (f"Account ending {a[-4:]} is also used by {', '.join(cross)}"
                    + (f" (on file for {', '.join(other_master)})" if other_master else "")
                    + ": one account behind several vendor names. Treat as one case.")
        else:
            text = (f"Same account ending {a[-4:]} on {len(others) + 1} invoices from {r['vendor_name']} "
                    f"({', '.join([r['invoice_id']] + [o['invoice_id'] for o in others])}): one call settles them all.")
        out[r["invoice_id"]] = {"account_last4": a[-4:], "invoices": [o["invoice_id"] for o in others],
                                "other_vendors": cross, "cross_vendor": bool(cross), "text": text}
    return out


def callback_sheet(log: dict[str, Any] | None, csv_path: Path, batches: "Batches | None" = None) -> list[dict[str, Any]]:
    """Morning call-back sheet: one line per vendor and invoice account among bank holds, earliest due first.
    Contact comes from the vendor master, which has contact_email and no phone column."""
    if not log:
        return []
    invoices = {r["invoice_id"]: r for r in _read_rows(csv_path)}
    vendors = _vendors()
    shared = shared_accounts(csv_path, batches)
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in log["decisions"]:
        inv = invoices.get(row["invoice_id"])
        if row["decision"] != "hold" or not set(row.get("rules") or []) & set(BANK_RULES) or inv is None:
            continue
        vid = inv["vendor_id"].strip()
        v = vendors.get(vid) or {}
        key = (vid, inv["remit_bank_account"].strip())
        g = groups.setdefault(key, {
            "vendor_id": vid, "vendor_name": v.get("vendor_name") or inv["vendor_name"],
            "contact_email": v.get("contact_email", ""), "phone_on_file": None,
            "invoice_account_last4": inv["remit_bank_account"].strip()[-4:],
            "invoice_routing": inv["remit_routing_number"].strip(),
            "account_on_file_last4": (v.get("bank_account_on_file") or "")[-4:],
            "routing_on_file": v.get("routing_number_on_file", ""),
            "bank_last_verified": v.get("bank_last_verified_date", ""),
            "invoices": [], "total": 0.0, "earliest_due": None, "bank_change_requested": False, "flags": []})
        g["invoices"].append(row["invoice_id"])
        g["total"] += float(inv["invoice_amount"])
        g["earliest_due"] = min(filter(None, [g["earliest_due"], inv["due_date"]]))
        g["bank_change_requested"] |= inv["bank_change_requested"].strip().upper() == "Y"
        sh = shared.get(row["invoice_id"])
        if sh and sh["cross_vendor"] and sh["text"] not in g["flags"]:
            g["flags"].append(sh["text"])
    out = sorted(groups.values(), key=lambda g: (g["earliest_due"] or "", g["vendor_name"]))
    for g in out:
        g["total"] = f"{g['total']:.2f}"
        g["ask"] = (f"Ask {g['vendor_name']} to confirm the account ending {g['invoice_account_last4']} "
                    f"(routing {g['invoice_routing']}). On file: ending {g['account_on_file_last4']}, routing "
                    f"{g['routing_on_file']}. Release only if they confirm.")
    return out


CALLBACK_COLUMNS = ["earliest_due", "vendor_id", "vendor_name", "contact_email", "phone_on_file", "invoices", "total",
                    "invoice_account_last4", "invoice_routing", "account_on_file_last4", "routing_on_file",
                    "bank_last_verified", "bank_change_requested", "flags", "ask"]


def mass_mismatch(log: dict[str, Any] | None, limit: float) -> dict[str, Any] | None:
    """Share of the batch with bank_account_mismatch, and whether it passes the limit."""
    if not log or not log.get("decisions"):
        return None
    rows = log["decisions"]
    hits = [r["invoice_id"] for r in rows if "bank_account_mismatch" in (r.get("rules") or [])]
    share = len(hits) / len(rows)
    out = {"count": len(hits), "invoices": len(rows), "share": round(share, 4), "limit": limit,
           "triggered": share >= limit}
    if out["triggered"]:
        out["message"] = (f"{len(hits)} of {len(rows)} invoices ({share:.0%}) have a bank account that differs from "
                          f"the vendor master, above the {limit:.0%} limit. Before calling vendors one by one, "
                          "confirm the vendor master is current: a stale master would explain a mass mismatch. "
                          "The holds stay either way.")
    return out


def callback_key(row: dict[str, Any]) -> str:
    return f"{row['vendor_id']}:{row['invoice_account_last4']}"


class CallbackLog:
    """Append-only record of call-back answers (who, when, confirm or reject). It is a separate file from the
    bot's decision and audit logs. Recording an answer does not release a hold, change a decision, or edit the
    vendor master: a person still does that in the payables system."""

    def __init__(self, path: Path = CALLBACK_LOG) -> None:
        self.path = path

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a") as f:
            f.write(json.dumps(entry) + "\n")
        return entry

    def status(self, batch: str) -> dict[str, dict[str, Any]]:
        """Latest answer per call-back row, with how many answers were recorded."""
        out: dict[str, dict[str, Any]] = {}
        for e in self.entries():
            if e.get("batch") == batch:
                prev = out.get(e["key"])
                out[e["key"]] = e | {"answers": (prev["answers"] if prev else 0) + 1}
        return out


def write_callback_csv(sheet: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CALLBACK_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for g in sheet:
            w.writerow(g | {"invoices": "; ".join(g["invoices"]), "flags": " | ".join(g["flags"]),
                            "phone_on_file": "none in vendor master",
                            "bank_change_requested": "Y" if g["bank_change_requested"] else "N"})


def source_info(path: Path) -> dict[str, Any]:
    st = path.stat()
    rel = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else path.name
    return {"file": rel, "sha256": sha256(path)[:12],
            "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")}


class Batches:
    """November (with the bot's saved log) plus any uploaded batch. Live batch runs are kept in memory."""

    def __init__(self, upload_dir: Path = UPLOAD_DIR, saved_logs: dict[str, Path] | None = None) -> None:
        self.upload_dir = upload_dir
        self.saved_logs = saved_logs if saved_logs is not None else {"november": NOVEMBER_LOG, "december": DECEMBER_LOG}
        self.live_logs: dict[str, dict[str, Any]] = {}

    def all(self) -> dict[str, dict[str, Any]]:
        out = {"november": {"name": "november", "label": "November 2026", "csv": DEFAULT_INVOICES,
                            "default_as_of": DEFAULT_AS_OF.isoformat(), "source": "data/november_invoices.csv"}}
        if DECEMBER_CSV.exists():
            log = self.saved_log("december")
            out["december"] = {"name": "december", "label": "December 2026", "csv": DECEMBER_CSV,
                               "default_as_of": log["as_of_date"] if log else date.today().isoformat(),
                               "source": "data/december_invoices.csv"}
        if self.upload_dir.exists():
            for p in sorted(self.upload_dir.glob("*.csv")):
                if p.stem in RESERVED_BATCHES:
                    continue
                out[p.stem] = {"name": p.stem, "label": p.stem.replace("_", " ").replace("-", " ").title(),
                               "csv": p, "default_as_of": date.today().isoformat(),
                               "source": f"uploaded ({p.name})"}
        return out

    def get(self, name: str) -> dict[str, Any] | None:
        return self.all().get(name)

    def holds(self) -> dict[str, dict[str, Any]]:
        """Invoices the bot has already put on hold in a real (saved) run. Live runs load these and never
        re-decide them; only a person can release a hold."""
        holds: dict[str, dict[str, Any]] = {}
        for path in self.saved_logs.values():
            if path.exists():
                holds |= load_holds(path)
        return holds

    def log_path(self, name: str) -> Path | None:
        p = self.saved_logs.get(name)
        return p if p is not None and p.exists() else None

    def saved_log(self, name: str) -> dict[str, Any] | None:
        """The bot's own saved decision log from a real run (November, December)."""
        p = self.log_path(name)
        return json.loads(p.read_text()) if p else None

    def holds_sources(self) -> list[str]:
        return [str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else p.name
                for p in self.saved_logs.values() if p.exists()]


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
                   actions_factory: Any = None, holds: dict[str, dict[str, Any]] | None = None
                   ) -> AsyncIterator[dict[str, Any]]:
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
        holds_path = run_dir / "holds.json"
        holds_path.write_text(json.dumps({"holds": [{"invoice_id": k} | v for k, v in (holds or {}).items()]}))
        graph = build_graph(actions_factory=actions_factory, audit_path=audit)
        state = initial_state(as_of, None, batch, vendors_csv, rules_path, holds_path)
        yield {"type": "start", "as_of": as_of.isoformat(), "invoice_id": invoice_id,
               "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "nodes": ["matching", "deciding"], "invoices": sum(1 for _ in _read_rows(batch)),
               "existing_holds": sorted(holds or {}),
               "already_held": bool(invoice_id and invoice_id in (holds or {}))}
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
def create_app(batches: Batches | None = None, actions_factory: Any = None,
               callback_log: CallbackLog | None = None, mass_mismatch_share: float | None = None) -> Starlette:
    batches = batches or Batches()
    callback_log = callback_log or CallbackLog()
    if mass_mismatch_share is None:
        mass_mismatch_share = float(os.environ.get("DASHBOARD_MASS_MISMATCH_SHARE") or DEFAULT_MASS_MISMATCH_SHARE)
    run_lock = asyncio.Lock()
    write_lock = asyncio.Lock()

    def sheet_with_status(name: str, log: dict[str, Any] | None, csv_path: Path) -> list[dict[str, Any]]:
        sheet = callback_sheet(log, csv_path, batches) if log else []
        status = callback_log.status(name)
        return [g | {"key": callback_key(g), "answer": status.get(callback_key(g))} for g in sheet]

    async def record_callback(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except ValueError:
            return JSONResponse({"error": "Send JSON."}, status_code=400)
        name = str(body.get("batch") or "")
        b = batches.get(name)
        if b is None:
            return JSONResponse({"error": "No such batch."}, status_code=404)
        answer = body.get("answer")
        if answer not in ("confirm", "reject"):
            return JSONResponse({"error": "answer must be confirm or reject."}, status_code=400)
        person = " ".join(str(body.get("person") or "").split())[:80]
        if not person:
            return JSONResponse({"error": "Say who made the call (person)."}, status_code=400)
        note = "".join(ch for ch in str(body.get("note") or "") if ch.isprintable())[:500]
        log = batches.saved_log(name) or batches.live_logs.get(name)
        rows = {callback_key(g): g for g in callback_sheet(log, b["csv"], batches)} if log else {}
        row = rows.get(str(body.get("key") or ""))
        if row is None:
            return JSONResponse({"error": "That call-back isn't on this batch's sheet."}, status_code=404)
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "batch": name, "key": callback_key(row),
                 "vendor_id": row["vendor_id"], "vendor_name": row["vendor_name"], "invoices": row["invoices"],
                 "invoice_account_last4": row["invoice_account_last4"], "answer": answer, "person": person,
                 "note": note, "effect": "recorded only: holds, decisions and the vendor master are unchanged"}
        async with write_lock:
            callback_log.append(entry)
        return JSONResponse(entry)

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
            log = log | {"decisions": add_plain_reasons(log["decisions"], b["csv"], batches)}
        holds = batches.holds()
        sources = {"batch": source_info(b["csv"]) | {"rows": len(invoices)},
                   "vendor_master": source_info(DEFAULT_VENDORS),
                   "existing_holds": {"from": ", ".join(batches.holds_sources()), "invoices": sorted(holds)}}
        lp = batches.log_path(name) if saved else None
        return JSONResponse({"name": name, "label": b["label"], "source": b["source"],
                             "default_as_of": b["default_as_of"], "invoices": invoices,
                             "log": log, "log_kind": kind if log else None,
                             "log_file": str(lp.relative_to(ROOT)) if lp and lp.is_relative_to(ROOT) else (lp.name if lp else None),
                             "shared_accounts": shared_accounts(b["csv"], batches),
                             "callbacks": sheet_with_status(name, log, b["csv"]),
                             "mass_mismatch": mass_mismatch(log, mass_mismatch_share),
                             "sources": sources})

    async def callbacks_csv(req: Request) -> Response:
        name = req.path_params["name"]
        b = batches.get(name)
        if b is None:
            return JSONResponse({"error": "No such batch."}, status_code=404)
        log = batches.saved_log(name) or batches.live_logs.get(name)
        tmp = Path(tempfile.mkdtemp()) / "callbacks.csv"
        write_callback_csv(callback_sheet(log, b["csv"], batches), tmp)
        body = tmp.read_text()
        shutil.rmtree(tmp.parent, ignore_errors=True)
        return Response(body, media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}_callback_sheet.csv"'})

    async def upload(req: Request) -> JSONResponse:
        name = (req.query_params.get("name") or "").strip().lower()
        if not BATCH_NAME_RE.match(name) or name in RESERVED_BATCHES:
            return JSONResponse({"errors": ["Batch name: lowercase letters, digits, - or _, and not 'november' or 'december'."]},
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
                    async for ev in live_run(b["csv"], as_of, invoice_id, actions_factory=actions_factory,
                                             holds=batches.holds()):
                        if ev["type"] == "node" and ev["node"] == "deciding":
                            if ev.get("row"):
                                ev["row"] = add_plain_reasons([ev["row"]], b["csv"], batches)[0]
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
        Route("/api/batches/{name}/callbacks.csv", callbacks_csv),
        Route("/api/upload", upload, methods=["POST"]),
        Route("/api/callbacks", record_callback, methods=["POST"]),
        Route("/api/run", run, methods=["POST"]),
    ])
