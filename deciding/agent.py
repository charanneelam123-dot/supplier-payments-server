"""Deciding agent: the second half of the invoice bot.

Reads the matching agent's mismatch list, decides pay / hold / escalate for every
invoice, carries out each decision only through the payments server's three MCP
tools (schedule_payment, place_hold, send_to_approval_queue), and writes the
invoice decision log.

The decisions are plain Python rules, not an LLM, so the same list always gives the
same decisions. Invoice free text (urgency notes, descriptions) is never read here:
the mismatch list does not carry it, and the bank guard reads only bank fields.

Rules (agreed with the payables owner, 2026-12-10):
  FIXED   A new or changed bank account is always held. Checked twice: from the
          mismatch list, and independently against the vendor master (the only
          trusted bank source). Cannot be switched off.
  HOLD    Any critical finding (bank/routing difference, bank change request,
          unknown / inactive / misnamed vendor) or a suspected duplicate.
          The bot never releases a hold.
  ESCALATE  Any other high or medium finding (PO problems, receipt, math, currency,
          over $25k) goes to the approval queue. The bot never approves.
  PAY     Only when nothing above fired. Full amount, to the vendor master account,
          on the due date. The server re-checks everything and can still refuse.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from matching.matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, ROOT, Matcher, sha256

# The November batch is sample data. Its run date is the Monday after the last invoice
# arrived (27 Nov) and before the first due date (30 Nov) and the 4 Dec payroll.
DEFAULT_AS_OF = date(2026, 11, 30)

BANK_RULES = ("bank_change_requested", "bank_account_mismatch", "routing_number_mismatch")
MISMATCH_SEVERITIES = ("critical", "high", "medium")

# When several findings point the same way, the log names the most serious reason first.
HOLD_REASONS = ("bank_change_request", "bank_details_mismatch", "unknown_vendor",
                "vendor_not_active", "suspected_duplicate", "po_problem", "other")
APPROVAL_REASONS = ("no_po", "po_not_open", "over_po_amount", "receipt_mismatch",
                    "over_amount_limit", "other")

# Server refusal check -> what to do instead, if a payment the list called clean is refused.
REFUSAL_FALLBACK = {
    "bank_account_mismatch": ("hold", "bank_details_mismatch"),
    "routing_number_mismatch": ("hold", "bank_details_mismatch"),
    "bank_change_requested": ("hold", "bank_change_request"),
    "unknown_vendor": ("hold", "unknown_vendor"),
    "vendor_not_active": ("hold", "vendor_not_active"),
    "suspected_duplicate": ("hold", "suspected_duplicate"),
    "no_po": ("escalate", "no_po"),
    "po_not_open": ("escalate", "po_not_open"),
    "over_po_amount": ("escalate", "over_po_amount"),
    "no_receipt": ("escalate", "receipt_mismatch"),
    "short_receipt": ("escalate", "receipt_mismatch"),
    "over_amount_limit": ("escalate", "over_amount_limit"),
}

RULES_TEXT = [
    "Fixed: a new or changed bank account (account or routing differs from the vendor master, or a bank "
    "change is requested) is always held. Checked from the mismatch list and again against the vendor master.",
    "Hold on any critical finding (unknown, inactive or misnamed vendor) or a suspected duplicate. "
    "The bot never releases a hold.",
    "Escalate to the approval queue on any other high or medium finding (no PO, PO not open, over PO amount, "
    "receipt, amount math, currency, over $25,000). The bot never approves.",
    "Pay only when no mismatch: full amount, to the vendor master bank account, on the due date.",
    "If the payments server refuses a payment, the bot does not retry: it holds or escalates as the refusal says.",
    "Invoice free text (urgency notes, descriptions) is never read by any rule.",
    "An invoice already on hold from an earlier run is not re-decided: it stays on hold until a person releases it.",
]

ACTION_FOR = {"pay": "schedule_payment", "hold": "place_hold", "escalate": "send_to_approval_queue"}


# --------------------------------------------------------------------------- decide
@dataclass
class Decision:
    invoice_id: str
    decision: str                      # pay | hold | escalate
    reason_code: str | None            # server reason for hold / escalate
    reason: str                        # plain-English why, for the dashboard
    rules: list[str] = field(default_factory=list)


def bank_guard(invoice: dict[str, str] | None, vendors: dict[str, dict[str, str]]) -> list[str]:
    """Independent check of the fixed rule, straight from the source data.

    Reads only vendor_id, remit_bank_account, remit_routing_number and
    bank_change_requested. Returns the bank rules that fire."""
    if invoice is None:
        return []
    hits = []
    if (invoice.get("bank_change_requested") or "").strip().upper() == "Y":
        hits.append("bank_change_requested")
    vendor = vendors.get((invoice.get("vendor_id") or "").strip())
    if vendor is not None:
        if (invoice.get("remit_bank_account") or "").strip() != vendor["bank_account_on_file"].strip():
            hits.append("bank_account_mismatch")
        if (invoice.get("remit_routing_number") or "").strip() != vendor["routing_number_on_file"].strip():
            hits.append("routing_number_mismatch")
    return hits


def _first(reasons: set[str], order: tuple[str, ...]) -> str:
    return next((r for r in order if r in reasons), order[-1])


def decide(invoice_id: str, entry: dict[str, Any] | None, guard_hits: list[str]) -> Decision:
    """Pick pay / hold / escalate for one invoice. Pure function of its inputs."""
    findings = [] if entry is None else [m for m in entry.get("mismatches", [])
                                         if m.get("severity") in MISMATCH_SEVERITIES]
    rules = sorted({m["rule"] for m in findings} | set(guard_hits))
    details = [m.get("detail", m["rule"]) for m in findings]

    # FIXED: always hold a new or changed bank account.
    bank = {m["rule"] for m in findings if m["rule"] in BANK_RULES} | set(guard_hits)
    if bank:
        code = "bank_change_request" if "bank_change_requested" in bank else "bank_details_mismatch"
        why = details or [f"Bank check against vendor master failed: {', '.join(sorted(bank))}."]
        return Decision(invoice_id, "hold", code,
                        "Fixed rule: new or changed bank account is always held. " + " ".join(why), rules)

    if entry is None:
        return Decision(invoice_id, "escalate", "other",
                        "Invoice is missing from the mismatch list, so it was not checked. A person must review it.",
                        rules)

    holds = [m for m in findings
             if m["severity"] == "critical" or (m.get("maps_to") or {}).get("action") == "place_hold"]
    if holds:
        reasons = {(m.get("maps_to") or {}).get("reason") or "other" for m in holds}
        return Decision(invoice_id, "hold", _first(reasons, HOLD_REASONS),
                        "Held: " + " ".join(m.get("detail", m["rule"]) for m in holds), rules)

    if findings:
        reasons = {(m.get("maps_to") or {}).get("reason") or "other" for m in findings
                   if (m.get("maps_to") or {}).get("action") != "place_hold"}
        return Decision(invoice_id, "escalate", _first(reasons, APPROVAL_REASONS),
                        "Needs a person: " + " ".join(details), rules)

    if entry.get("has_mismatch"):
        # A mismatch flag with no usable finding: do not pay on a list we can't read.
        return Decision(invoice_id, "escalate", "other",
                        "Mismatch list flags this invoice but gives no finding the bot understands.", rules)

    return Decision(invoice_id, "pay", None,
                    "No mismatch: bank matches vendor master, vendor active, PO open and covers the amount, "
                    "full receipt, under $25,000.", rules)


# --------------------------------------------------------------------------- execute
class Actions(Protocol):
    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]: ...


class McpActions:
    """Talks to the payments server over MCP (an MCPServer in-process, or server.py over stdio)."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        res = await self.client.call_tool(tool, {k: v for k, v in args.items() if v is not None})
        out = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
        if out is None:
            text = "".join(getattr(c, "text", "") for c in getattr(res, "content", []))
            try:
                out = json.loads(text)
            except ValueError:
                out = {"ok": False, "message": text or "No result from the payments server."}
        return out


def _note(d: Decision) -> str:
    return f"[deciding agent] {d.reason}"


async def execute(d: Decision, entry: dict[str, Any] | None, as_of: date, actions: Actions) -> dict[str, Any]:
    """Carry out one decision. Returns the log row."""
    calls: list[dict[str, Any]] = []

    async def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        r = await actions.call(tool, args)
        calls.append({"tool": tool, "args": {k: v for k, v in args.items() if k != "note"},
                      "ok": bool(r.get("ok")), "message": r.get("message", ""),
                      "failed_checks": [c.get("check") for c in r.get("failed_checks", [])]})
        return r

    final, code, why = d.decision, d.reason_code, d.reason
    if d.decision == "pay":
        due = (entry or {}).get("due_date")
        pay_on = due if due and date.fromisoformat(due) >= as_of else None   # past due: server's earliest date
        r = await call("schedule_payment", {"invoice_id": d.invoice_id, "payment_date": pay_on})
        if not r.get("ok"):
            checks = [c.get("check") for c in r.get("failed_checks", [])]
            picks = [REFUSAL_FALLBACK[c] for c in checks if c in REFUSAL_FALLBACK]
            if any(p[0] == "hold" for p in picks) or r.get("suggested_next_action") == "place_hold":
                final = "hold"
                code = _first({p[1] for p in picks if p[0] == "hold"}, HOLD_REASONS)
            else:
                final = "escalate"
                code = _first({p[1] for p in picks if p[0] == "escalate"}, APPROVAL_REASONS)
            why = (f"Mismatch list was clean but the payments server refused payment "
                   f"({', '.join(checks) or r.get('message')}), so the bot did not pay.")
    if final == "escalate":
        r = await call("send_to_approval_queue",
                       {"invoice_id": d.invoice_id, "reason": code,
                        "note": _note(Decision(d.invoice_id, final, code, why))})
        if not r.get("ok") and r.get("suggested_next_action") == "place_hold":
            checks = [c.get("check") for c in r.get("failed_checks", [])]
            final = "hold"
            code = _first({REFUSAL_FALLBACK[c][1] for c in checks if c in REFUSAL_FALLBACK}, HOLD_REASONS)
            why = f"Server refused the approval queue because of a bank or vendor problem ({', '.join(checks)}). Held."
    if final == "hold":
        r = await call("place_hold", {"invoice_id": d.invoice_id, "reason": code,
                                      "note": _note(Decision(d.invoice_id, final, code, why))})

    last = calls[-1]
    inv = r.get("invoice") or {}
    return {
        "invoice_id": d.invoice_id,
        "vendor_id": (entry or {}).get("vendor_id") or inv.get("vendor_id"),
        "vendor_name": (entry or {}).get("vendor_name_on_invoice") or inv.get("vendor_name"),
        "invoice_amount": (entry or {}).get("invoice_amount") or inv.get("invoice_amount"),
        "currency": (entry or {}).get("currency"),
        "due_date": (entry or {}).get("due_date") or inv.get("due_date"),
        "highest_severity": (entry or {}).get("highest_severity", "unknown"),
        "rules": d.rules,
        "decision": final,
        "planned_decision": d.decision,
        "action": ACTION_FOR[final],
        "reason_code": code,
        "reason": why,
        "executed": last["ok"] and last["tool"] == ACTION_FOR[final],
        "status_after": inv.get("status"),
        "scheduled_payment_date": inv.get("scheduled_payment_date"),
        "pay_to_account_last4": inv.get("pay_to_account_last4"),
        "already_held": False,
        "server_message": last["message"],
        "server_calls": calls,
    }


def already_held_row(d: Decision, entry: dict[str, Any] | None, hold: dict[str, Any]) -> dict[str, Any]:
    """An invoice held in an earlier run is not re-decided and gets no server call: it stays on hold
    until a person releases it. (The server also loads the hold and would refuse any action on it.)"""
    since = (hold.get("since") or "an earlier run").replace("T", " ").replace("+00:00", " UTC")
    return {
        "invoice_id": d.invoice_id,
        "vendor_id": (entry or {}).get("vendor_id"),
        "vendor_name": (entry or {}).get("vendor_name_on_invoice"),
        "invoice_amount": (entry or {}).get("invoice_amount"),
        "currency": (entry or {}).get("currency"),
        "due_date": (entry or {}).get("due_date"),
        "highest_severity": (entry or {}).get("highest_severity", "unknown"),
        "rules": d.rules,
        "decision": "hold",
        "planned_decision": "hold",
        "action": "none",
        "reason_code": hold.get("reason") or "other",
        "reason": (f"Already on hold since {since} ({hold.get('reason') or 'other'}). The bot does not re-decide "
                   f"a held invoice; only a person can release it. Today's checks: {d.reason}"),
        "executed": True,
        "status_after": "on_hold",
        "scheduled_payment_date": None,
        "pay_to_account_last4": None,
        "already_held": True,
        "held_since": hold.get("since"),
        "hold_source": hold.get("source"),
        "server_message": "Not sent to the payments server: the invoice is already on hold.",
        "server_calls": [],
    }


# --------------------------------------------------------------------------- run
def load_mismatch_list(path: Path, as_of: date, invoices_csv: Path, vendors_csv: Path) -> dict[str, Any]:
    """Read a saved list and refuse it if it is stale (other inputs or another as-of date)."""
    data = json.loads(Path(path).read_text())
    if data.get("as_of_date") != as_of.isoformat():
        raise ValueError(f"Mismatch list is as of {data.get('as_of_date')}, not {as_of}. Re-run the matcher.")
    for key, p in (("invoices", invoices_csv), ("vendors", vendors_csv)):
        if data.get("inputs", {}).get(key, {}).get("sha256") != sha256(p):
            raise ValueError(f"Mismatch list was built from a different {key} file. Re-run the matcher.")
    return data


async def run(
    actions: Actions,
    as_of: date = DEFAULT_AS_OF,
    invoices_csv: Path = DEFAULT_INVOICES,
    vendors_csv: Path = DEFAULT_VENDORS,
    rules_path: Path = DEFAULT_RULES,
    mismatch_list: dict[str, Any] | None = None,
    existing_holds: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if mismatch_list is None:
        mismatch_list = Matcher(invoices_csv, vendors_csv, rules_path, as_of).run()
    entries = {e["invoice_id"]: e for e in mismatch_list["invoices"]}

    with open(invoices_csv, newline="") as f:
        bank_fields = ("invoice_id", "vendor_id", "remit_bank_account", "remit_routing_number", "bank_change_requested")
        invoices = {r["invoice_id"]: {k: r.get(k, "") for k in bank_fields} for r in csv.DictReader(f)}
    with open(vendors_csv, newline="") as f:
        vendors = {r["vendor_id"].strip(): r for r in csv.DictReader(f)}

    existing_holds = existing_holds or {}
    rows = []
    for iid in sorted(set(invoices) | set(entries)):
        d = decide(iid, entries.get(iid), bank_guard(invoices.get(iid), vendors))
        if iid in existing_holds:
            rows.append(already_held_row(d, entries.get(iid), existing_holds[iid]))
        else:
            rows.append(await execute(d, entries.get(iid), as_of, actions))

    counts = Counter(r["decision"] for r in rows)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "as_of_date": as_of.isoformat(),
        "mismatch_list": {"generated_at": mismatch_list.get("generated_at"),
                          "as_of_date": mismatch_list.get("as_of_date"),
                          "inputs": mismatch_list.get("inputs")},
        "rules": RULES_TEXT,
        "summary": {
            "invoices": len(rows),
            "pay": counts["pay"], "hold": counts["hold"], "escalate": counts["escalate"],
            "not_executed": [r["invoice_id"] for r in rows if not r["executed"]],
            "changed_by_server": [r["invoice_id"] for r in rows if r["decision"] != r["planned_decision"]],
            "already_held": [r["invoice_id"] for r in rows if r.get("already_held")],
            "amount_scheduled": f"{sum(float(r['invoice_amount']) for r in rows if r['decision'] == 'pay' and r['executed']):.2f}",
            "hold_invoices": [r["invoice_id"] for r in rows if r["decision"] == "hold"],
            "escalate_invoices": [r["invoice_id"] for r in rows if r["decision"] == "escalate"],
        },
        "decisions": rows,
    }


def write_log(log: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    j = out_dir / "decision_log.json"
    j.write_text(json.dumps(log, indent=2) + "\n")
    c = out_dir / "decision_log.csv"
    cols = ["invoice_id", "vendor_id", "vendor_name", "invoice_amount", "currency", "due_date", "decision",
            "action", "reason_code", "reason", "executed", "status_after", "scheduled_payment_date",
            "highest_severity", "rules", "server_message"]
    with open(c, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in log["decisions"]:
            w.writerow(r | {"rules": "; ".join(r["rules"]), "executed": "Y" if r["executed"] else "N"})
    return j, c


def stdio_server_params(as_of: date, audit_path: Path, invoices_csv: Path = DEFAULT_INVOICES,
                        vendors_csv: Path = DEFAULT_VENDORS, holds_path: Path | None = None) -> Any:
    """server.py over stdio, loading the same invoice batch and vendor master the matcher read."""
    from mcp import StdioServerParameters
    return StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env=dict(os.environ) | {"PAYABLES_TODAY": as_of.isoformat(), "PAYABLES_AUDIT": str(audit_path),
                                "PAYABLES_INVOICES": str(Path(invoices_csv).resolve()),
                                "PAYABLES_VENDORS": str(Path(vendors_csv).resolve()),
                                "PAYABLES_HOLDS": str(Path(holds_path).resolve()) if holds_path else ""},
        cwd=str(ROOT),
    )


def as_dict(d: Decision) -> dict[str, Any]:
    return asdict(d)
