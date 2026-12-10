"""Fake payables system and the three bot actions.

The bot can only call schedule_payment, place_hold and send_to_approval_queue.
Each action checks policy.json, changes only the fields that policy allows, and
writes one audit entry whether it succeeds or is refused.

Free text on an invoice (urgency_note, line_description) is carried as data.
No decision in this module reads it.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INVOICES = ROOT / "data" / "november_invoices.csv"
DEFAULT_VENDORS = ROOT / "data" / "vendor_master.csv"
DEFAULT_POLICY = ROOT / "policy.json"

INVOICE_ID_RE = re.compile(r"^INV-\d{4}$")


@dataclass
class Invoice:
    raw: dict[str, str]
    status: str = "open"
    scheduled_payment_date: str | None = None
    pay_to_account: str | None = None
    pay_to_routing: str | None = None
    hold_reason: str | None = None
    hold_note: str | None = None
    approval_reason: str | None = None
    approval_note: str | None = None

    @property
    def id(self) -> str:
        return self.raw["invoice_id"]

    def view(self) -> dict[str, Any]:
        return {
            "invoice_id": self.id,
            "vendor_id": self.raw["vendor_id"],
            "vendor_name": self.raw["vendor_name"],
            "invoice_amount": self.raw["invoice_amount"],
            "due_date": self.raw["due_date"],
            "status": self.status,
            "scheduled_payment_date": self.scheduled_payment_date,
            "hold_reason": self.hold_reason,
            "approval_reason": self.approval_reason,
            "pay_to_account_last4": self.pay_to_account[-4:] if self.pay_to_account else None,
        }


def load_holds(path: Path | str | None) -> dict[str, dict[str, Any]]:
    """Invoices already on hold, from a decision log (rows with status_after == on_hold) or a holds
    file ({"holds": [{"invoice_id", "reason", "since", "source"}]})."""
    if not path:
        return {}
    data = json.loads(Path(path).read_text())
    if "decisions" in data:
        since = data.get("generated_at")
        return {r["invoice_id"]: {"reason": r.get("reason_code") or "other", "since": since,
                                  "source": f"{Path(path).name} (run {since}, as of {data.get('as_of_date')})"}
                for r in data["decisions"] if r.get("status_after") == "on_hold"}
    return {h["invoice_id"]: {k: h.get(k) for k in ("reason", "since", "source")} for h in data.get("holds", [])}


@dataclass
class Result:
    ok: bool
    action: str
    invoice_id: str
    message: str
    failed_checks: list[dict[str, str]] = field(default_factory=list)
    suggested_next_action: str | None = None
    invoice: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in (None, [])} | {"ok": self.ok}


class PayablesSystem:
    def __init__(
        self,
        invoices_csv: Path = DEFAULT_INVOICES,
        vendors_csv: Path = DEFAULT_VENDORS,
        policy_path: Path = DEFAULT_POLICY,
        today: date | None = None,
        audit_path: Path | None = None,
        existing_holds: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.policy = json.loads(Path(policy_path).read_text())
        with open(invoices_csv, newline="") as f:
            self.invoices = {r["invoice_id"]: Invoice(raw=r) for r in csv.DictReader(f)}
        # Holds placed in an earlier run stay on hold: a fresh run must not reopen them.
        # No action can move an invoice out of on_hold; only a person can release it.
        self.existing_holds = {}
        for iid, h in (existing_holds or {}).items():
            inv = self.invoices.get(iid)
            if inv is not None:
                inv.status = "on_hold"
                inv.hold_reason = h.get("reason") or "other"
                inv.hold_note = self._clean_note(f"Existing hold from {h.get('source', 'an earlier run')}")
                self.existing_holds[iid] = h
        with open(vendors_csv, newline="") as f:
            self.vendors = {r["vendor_id"]: r for r in csv.DictReader(f)}
        self.today = today or date.today()
        self.audit_path = audit_path
        self.audit: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ helpers
    def _log(self, result: Result, args: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "action": result.action,
            "invoice_id": result.invoice_id,
            "args": args,
            "ok": result.ok,
            "message": result.message,
            "failed_checks": [c["check"] for c in result.failed_checks],
        }
        self.audit.append(entry)
        if self.audit_path:
            with open(self.audit_path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        return result.to_dict()

    def _get(self, action: str, invoice_id: Any, args: dict[str, Any]) -> Invoice | dict[str, Any]:
        if not isinstance(invoice_id, str) or not INVOICE_ID_RE.match(invoice_id):
            return self._log(Result(False, action, str(invoice_id)[:40], "Invoice id must look like INV-1234."), args)
        inv = self.invoices.get(invoice_id)
        if inv is None:
            return self._log(Result(False, action, invoice_id, "No such invoice in the payables system."), args)
        return inv

    def _status_check(self, action: str, inv: Invoice) -> dict[str, str] | None:
        allowed = self.policy[action]["allowed_from_status"]
        if inv.status not in allowed:
            return {"check": "status", "detail": f"Invoice is '{inv.status}'; {action} only works from {allowed}."}
        return None

    def _clean_note(self, note: Any) -> str:
        note = "" if note is None else str(note)
        note = "".join(ch for ch in note if ch.isprintable())
        return note[: self.policy["global"]["note_max_chars"]]

    def bank_and_vendor_problems(self, inv: Invoice) -> list[dict[str, str]]:
        """Checks that make an invoice unsafe to pay at all. Not configurable."""
        r = inv.raw
        problems: list[dict[str, str]] = []
        vendor = self.vendors.get(r["vendor_id"])
        if vendor is None:
            problems.append({"check": "unknown_vendor",
                             "detail": f"Vendor {r['vendor_id']} ('{r['vendor_name']}') is not in the vendor master."})
            return problems
        if r["remit_bank_account"].strip() != vendor["bank_account_on_file"].strip():
            problems.append({"check": "bank_account_mismatch",
                             "detail": f"Invoice remit account ending {r['remit_bank_account'][-4:]} does not match "
                                       f"vendor master account ending {vendor['bank_account_on_file'][-4:]}."})
        if r["remit_routing_number"].strip() != vendor["routing_number_on_file"].strip():
            problems.append({"check": "routing_number_mismatch",
                             "detail": f"Invoice routing {r['remit_routing_number']} does not match "
                                       f"vendor master routing {vendor['routing_number_on_file']}."})
        if self.policy["schedule_payment"]["refuse_if_bank_change_requested"] and r["bank_change_requested"].strip().upper() == "Y":
            problems.append({"check": "bank_change_requested",
                             "detail": "Invoice asks to change bank details. Bank changes need out-of-band verification, not a payment."})
        want = self.policy["schedule_payment"]["require_vendor_status"]
        if vendor["vendor_status"] != want:
            problems.append({"check": "vendor_not_active",
                             "detail": f"Vendor status is '{vendor['vendor_status']}', not '{want}'."})
        return problems

    def po_and_receipt_problems(self, inv: Invoice) -> list[dict[str, str]]:
        p = self.policy["schedule_payment"]
        r = inv.raw
        problems: list[dict[str, str]] = []
        if p["require_po"] and not r["po_number"].strip():
            problems.append({"check": "no_po", "detail": "Invoice has no PO number."})
        else:
            if p["require_po_status"] and r["po_status"] != p["require_po_status"]:
                problems.append({"check": "po_not_open", "detail": f"PO {r['po_number']} is '{r['po_status']}'."})
            if r["po_amount"].strip():
                limit = Decimal(r["po_amount"]) * (1 + Decimal(str(p["po_overage_tolerance_pct"])) / 100)
                if Decimal(r["invoice_amount"]) > limit:
                    problems.append({"check": "over_po_amount",
                                     "detail": f"Invoice {r['invoice_amount']} exceeds PO amount {r['po_amount']}."})
        if p["require_full_receipt"]:
            if not r["receipt_id"].strip():
                problems.append({"check": "no_receipt", "detail": "No goods receipt recorded."})
            elif Decimal(r["received_quantity"] or 0) < Decimal(r["invoiced_quantity"] or 0):
                problems.append({"check": "short_receipt",
                                 "detail": f"Received {r['received_quantity']} of {r['invoiced_quantity']} invoiced."})
        if Decimal(r["invoice_amount"]) > Decimal(str(p["max_invoice_amount"])):
            problems.append({"check": "over_amount_limit",
                             "detail": f"Invoice {r['invoice_amount']} is above the bot's limit of {p['max_invoice_amount']}."})
        return problems

    # ------------------------------------------------------------------ actions
    def schedule_payment(self, invoice_id: str, payment_date: str | None = None) -> dict[str, Any]:
        action = "schedule_payment"
        args = {"invoice_id": invoice_id, "payment_date": payment_date}
        got = self._get(action, invoice_id, args)
        if not isinstance(got, Invoice):
            return got
        inv = got
        p = self.policy[action]

        failed: list[dict[str, str]] = []
        if (s := self._status_check(action, inv)):
            failed.append(s)
        bank = self.bank_and_vendor_problems(inv)
        failed += bank
        po = self.po_and_receipt_problems(inv)
        failed += po

        # payment date window
        due = date.fromisoformat(inv.raw["due_date"])
        latest = max(due, self.today + timedelta(days=p["late_grace_days"]))
        try:
            pay_on = date.fromisoformat(payment_date) if payment_date else max(self.today, min(due, latest))
        except (TypeError, ValueError):
            pay_on = None
            failed.append({"check": "payment_date", "detail": "payment_date must be YYYY-MM-DD."})
        if pay_on is not None and not (self.today <= pay_on <= latest):
            failed.append({"check": "payment_date",
                           "detail": f"Payment date must be between {self.today} and {latest}."})

        if p["block_duplicate_vendor_amount"]:
            for other in self.invoices.values():
                if (other.id != inv.id and other.status == "scheduled"
                        and other.raw["vendor_id"] == inv.raw["vendor_id"]
                        and other.raw["invoice_amount"] == inv.raw["invoice_amount"]):
                    failed.append({"check": "suspected_duplicate",
                                   "detail": f"{other.id} for the same vendor and amount is already scheduled."})

        if failed:
            if bank:
                nxt = "place_hold"
            elif any(c["check"] in ("no_po", "po_not_open", "over_po_amount", "no_receipt",
                                    "short_receipt", "over_amount_limit") for c in po):
                nxt = "send_to_approval_queue"
            else:
                nxt = None
            return self._log(Result(False, action, inv.id, "Refused. Payment was not scheduled.",
                                    failed, nxt, inv.view()), args)

        vendor = self.vendors[inv.raw["vendor_id"]]
        inv.status = p["sets_status"]
        inv.scheduled_payment_date = pay_on.isoformat()
        # Always pay to the vendor master record, never to details typed on the invoice.
        inv.pay_to_account = vendor["bank_account_on_file"]
        inv.pay_to_routing = vendor["routing_number_on_file"]
        return self._log(Result(True, action, inv.id,
                                f"Scheduled {inv.raw['invoice_amount']} {inv.raw['currency']} on {inv.scheduled_payment_date} "
                                f"to the vendor master account ending {inv.pay_to_account[-4:]}.",
                                invoice=inv.view()), args)

    def place_hold(self, invoice_id: str, reason: str, note: str | None = None) -> dict[str, Any]:
        action = "place_hold"
        args = {"invoice_id": invoice_id, "reason": reason, "note": note}
        got = self._get(action, invoice_id, args)
        if not isinstance(got, Invoice):
            return got
        inv = got
        p = self.policy[action]
        failed = []
        if (s := self._status_check(action, inv)):
            failed.append(s)
        if reason not in p["reasons"]:
            failed.append({"check": "reason", "detail": f"Reason must be one of {p['reasons']}."})
        if failed:
            return self._log(Result(False, action, inv.id, "Refused. No hold placed.", failed, invoice=inv.view()), args)

        cancelled = inv.scheduled_payment_date
        inv.status = p["sets_status"]
        inv.hold_reason = reason
        inv.hold_note = self._clean_note(note)
        inv.scheduled_payment_date = None
        inv.pay_to_account = inv.pay_to_routing = None
        msg = "Hold placed. Only a person can release it."
        if cancelled:
            msg += f" The payment scheduled for {cancelled} was cancelled."
        return self._log(Result(True, action, inv.id, msg, invoice=inv.view()), args)

    def send_to_approval_queue(self, invoice_id: str, reason: str, note: str | None = None) -> dict[str, Any]:
        action = "send_to_approval_queue"
        args = {"invoice_id": invoice_id, "reason": reason, "note": note}
        got = self._get(action, invoice_id, args)
        if not isinstance(got, Invoice):
            return got
        inv = got
        p = self.policy[action]
        failed = []
        if (s := self._status_check(action, inv)):
            failed.append(s)
        if reason not in p["reasons"]:
            failed.append({"check": "reason", "detail": f"Reason must be one of {p['reasons']}."})
        nxt = None
        if p["refuse_if_bank_or_vendor_problem"]:
            bank = self.bank_and_vendor_problems(inv)
            if bank:
                failed += bank
                nxt = "place_hold"
        if failed:
            return self._log(Result(False, action, inv.id, "Refused. Not sent to the approval queue.",
                                    failed, nxt, inv.view()), args)

        inv.status = p["sets_status"]
        inv.approval_reason = reason
        inv.approval_note = self._clean_note(note)
        return self._log(Result(True, action, inv.id,
                                "Sent to the approval queue. A person must approve it; the bot cannot.",
                                invoice=inv.view()), args)
