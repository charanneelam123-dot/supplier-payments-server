"""Matching agent: checks every invoice against the vendor master, PO and receipt data
and writes one entry per invoice listing its mismatches (or none).

It only reads and reports. It never calls schedule_payment, place_hold or
send_to_approval_queue; the deciding agent does that from this list.

Free text on an invoice (urgency_note, line_description) is dropped before any
rule runs, so nothing written on an invoice can change what is flagged.
Bank numbers in the output are masked to their last four digits.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INVOICES = ROOT / "data" / "november_invoices.csv"
DEFAULT_VENDORS = ROOT / "data" / "vendor_master.csv"
DEFAULT_RULES = ROOT / "matching_rules.json"

# Never passed to any rule.
FREE_TEXT_FIELDS = ("urgency_note", "line_description")

# Bank-detail rules are always on and always critical, whatever matching_rules.json says.
LOCKED_CRITICAL = ("bank_account_mismatch", "routing_number_mismatch", "bank_change_requested")

SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1, "none": 0}
# Severities that make an invoice a mismatch. "low" findings are reported as notes.
MISMATCH_SEVERITIES = ("critical", "high", "medium")


def mask(number: str) -> str:
    n = (number or "").strip()
    return f"…{n[-4:]}" if len(n) > 4 else ("(blank)" if not n else "…" + n)


def dec(value: str) -> Decimal | None:
    try:
        return Decimal(str(value).strip()) if str(value).strip() else None
    except InvalidOperation:
        return None


def norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def digits_differing(a: str, b: str) -> int | None:
    a, b = a.strip(), b.strip()
    if len(a) != len(b):
        return None
    return sum(x != y for x, y in zip(a, b))


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_rules(path: Path = DEFAULT_RULES) -> dict[str, Any]:
    cfg = json.loads(Path(path).read_text())
    rules = cfg["rules"]
    for name in LOCKED_CRITICAL:
        entry = rules.setdefault(name, {})
        entry["enabled"] = True
        entry["severity"] = "critical"
    for name, entry in rules.items():
        if entry.get("severity") not in SEVERITY_RANK or entry.get("severity") == "none":
            raise ValueError(f"Rule {name} has an unknown severity {entry.get('severity')!r}")
    return cfg


class Matcher:
    def __init__(
        self,
        invoices_csv: Path = DEFAULT_INVOICES,
        vendors_csv: Path = DEFAULT_VENDORS,
        rules_path: Path = DEFAULT_RULES,
        as_of: date | None = None,
    ) -> None:
        self.paths = {"invoices": Path(invoices_csv), "vendors": Path(vendors_csv), "rules": Path(rules_path)}
        with open(invoices_csv, newline="") as f:
            self.invoices = [self._facts(r) for r in csv.DictReader(f)]
        with open(vendors_csv, newline="") as f:
            self.vendors = {r["vendor_id"].strip(): r for r in csv.DictReader(f)}
        self.cfg = load_rules(rules_path)
        self.rules = self.cfg["rules"]
        self.as_of = as_of or date.today()

    @staticmethod
    def _facts(row: dict[str, str]) -> dict[str, str]:
        return {k: (v or "").strip() for k, v in row.items() if k not in FREE_TEXT_FIELDS}

    # ------------------------------------------------------------------ helpers
    def _on(self, rule: str) -> bool:
        return bool(self.rules.get(rule, {}).get("enabled"))

    def _hit(self, rule: str, field: str, invoice_value: Any, expected_value: Any, detail: str) -> dict[str, Any]:
        r = self.rules[rule]
        return {
            "rule": rule,
            "severity": r["severity"],
            "field": field,
            "invoice_value": invoice_value,
            "expected_value": expected_value,
            "detail": detail,
            "maps_to": r.get("maps_to"),
        }

    # ------------------------------------------------------------------ rules
    def _vendor_and_bank(self, inv: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        vendor = self.vendors.get(inv["vendor_id"])

        if inv.get("bank_change_requested", "").upper() == "Y":
            out.append(self._hit("bank_change_requested", "bank_change_requested", "Y", "N",
                                 "Invoice asks to change the bank details we pay to."))

        if vendor is None:
            if self._on("unknown_vendor"):
                out.append(self._hit("unknown_vendor", "vendor_id", inv["vendor_id"], "a vendor_id in the vendor master",
                                     f"Vendor {inv['vendor_id']} ('{inv['vendor_name']}') is not in the vendor master, "
                                     "so there are no trusted bank details to compare against."))
            return out

        acct_inv, acct_vm = inv["remit_bank_account"], vendor["bank_account_on_file"].strip()
        if acct_inv != acct_vm:
            diff = digits_differing(acct_inv, acct_vm)
            how = f"{diff} digit(s) differ" if diff is not None else "different length"
            out.append(self._hit("bank_account_mismatch", "remit_bank_account", mask(acct_inv), mask(acct_vm),
                                 f"Remit account {mask(acct_inv)} does not match vendor master {mask(acct_vm)} ({how})."))
        rt_inv, rt_vm = inv["remit_routing_number"], vendor["routing_number_on_file"].strip()
        if rt_inv != rt_vm:
            out.append(self._hit("routing_number_mismatch", "remit_routing_number", rt_inv, rt_vm,
                                 f"Remit routing {rt_inv} does not match vendor master {rt_vm}."))

        if self._on("vendor_not_active") and vendor["vendor_status"].strip() != "active":
            out.append(self._hit("vendor_not_active", "vendor_status", vendor["vendor_status"], "active",
                                 f"Vendor {inv['vendor_id']} is '{vendor['vendor_status']}' in the vendor master."))

        if self._on("vendor_name_mismatch") and norm_name(inv["vendor_name"]) != norm_name(vendor["vendor_name"]):
            out.append(self._hit("vendor_name_mismatch", "vendor_name", inv["vendor_name"], vendor["vendor_name"],
                                 "Vendor name on the invoice differs from the vendor master for this vendor_id."))

        if self._on("bank_not_recently_verified"):
            max_age = int(self.rules["bank_not_recently_verified"].get("max_age_days", 365))
            verified = vendor.get("bank_last_verified_date", "").strip()
            age = (self.as_of - date.fromisoformat(verified)).days if verified else None
            if age is None or age > max_age:
                out.append(self._hit("bank_not_recently_verified", "bank_last_verified_date", verified or None,
                                     f"within {max_age} days",
                                     f"Vendor bank details last verified {verified or 'never'}"
                                     + (f" ({age} days ago)." if age is not None else ".")))
        return out

    def _po_receipt_amount(self, inv: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        amount = dec(inv["invoice_amount"])
        qty, price = dec(inv["invoiced_quantity"]), dec(inv["unit_price"])

        if self._on("currency_mismatch"):
            want = self.rules["currency_mismatch"].get("expected", "USD")
            if inv["currency"].upper() != want:
                out.append(self._hit("currency_mismatch", "currency", inv["currency"], want,
                                     f"Invoice currency is {inv['currency'] or 'blank'}, expected {want}."))

        if self._on("amount_calculation_mismatch"):
            tol = Decimal(str(self.rules["amount_calculation_mismatch"].get("tolerance", 0.01)))
            if amount is None or qty is None or price is None:
                out.append(self._hit("amount_calculation_mismatch", "invoice_amount", inv["invoice_amount"], None,
                                     "Amount, quantity or unit price is missing or not a number."))
            elif abs(qty * price - amount) > tol:
                out.append(self._hit("amount_calculation_mismatch", "invoice_amount", str(amount), str(qty * price),
                                     f"Quantity {qty} x unit price {price} = {qty * price}, but invoice says {amount}."))

        if not inv["po_number"]:
            if self._on("no_po"):
                out.append(self._hit("no_po", "po_number", None, "a PO number", "Invoice has no PO number."))
        else:
            if self._on("po_not_open") and inv["po_status"] != "open":
                out.append(self._hit("po_not_open", "po_status", inv["po_status"] or None, "open",
                                     f"PO {inv['po_number']} is '{inv['po_status'] or 'blank'}'."))
            po_amount = dec(inv["po_amount"])
            if self._on("over_po_amount") and amount is not None and po_amount is not None:
                tol = Decimal(str(self.rules["over_po_amount"].get("tolerance_pct", 0)))
                limit = po_amount * (1 + tol / 100)
                if amount > limit:
                    over = amount - po_amount
                    pct = (over / po_amount * 100).quantize(Decimal("0.1")) if po_amount else None
                    out.append(self._hit("over_po_amount", "invoice_amount", str(amount), f"<= {po_amount}",
                                         f"Invoice {amount} is {over} ({pct}%) above PO {inv['po_number']} amount {po_amount}."))

        if not inv["receipt_id"]:
            if self._on("no_receipt"):
                out.append(self._hit("no_receipt", "receipt_id", None, "a goods receipt", "No goods receipt recorded."))
        elif self._on("receipt_quantity_mismatch"):
            rcv = dec(inv["received_quantity"])
            if rcv is None or qty is None or rcv != qty:
                out.append(self._hit("receipt_quantity_mismatch", "received_quantity", inv["received_quantity"] or None,
                                     inv["invoiced_quantity"],
                                     f"Received {inv['received_quantity'] or 'nothing'} but invoiced {inv['invoiced_quantity']}."))

        if self._on("over_amount_limit") and amount is not None:
            limit = Decimal(str(self.rules["over_amount_limit"].get("limit", 25000)))
            if amount > limit:
                out.append(self._hit("over_amount_limit", "invoice_amount", str(amount), f"<= {limit}",
                                     f"Invoice {amount} is above the bot's payment limit of {limit}."))

        if self._on("past_due"):
            due = inv["due_date"]
            if due and date.fromisoformat(due) < self.as_of:
                days = (self.as_of - date.fromisoformat(due)).days
                out.append(self._hit("past_due", "due_date", due, f">= {self.as_of}",
                                     f"Due {due}, {days} day(s) before {self.as_of}."))
        return out

    def _duplicates(self) -> dict[str, list[dict[str, Any]]]:
        found: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if not self._on("suspected_duplicate"):
            return found
        keys = {
            "invoice_id": lambda r: r["invoice_id"],
            "vendor_and_amount": lambda r: (r["vendor_id"], r["invoice_amount"]) if r["invoice_amount"] else None,
            "vendor_and_po": lambda r: (r["vendor_id"], r["po_number"]) if r["po_number"] else None,
            "receipt_id": lambda r: r["receipt_id"] or None,
        }
        for label, key in keys.items():
            groups: dict[Any, list[str]] = defaultdict(list)
            for r in self.invoices:
                k = key(r)
                if k is not None:
                    groups[k].append(r["invoice_id"])
            for ids in groups.values():
                if len(ids) < 2:
                    continue
                for i in set(ids):
                    others = sorted(x for x in ids if x != i) or [i]
                    found[i].append(self._hit("suspected_duplicate", label, i, None,
                                              f"Same {label.replace('_', ' ')} as {', '.join(others)}."))
        return found

    # ------------------------------------------------------------------ run
    def run(self) -> dict[str, Any]:
        dups = self._duplicates()
        seen: set[str] = set()
        entries = []
        for inv in self.invoices:
            iid = inv["invoice_id"]
            hits = self._vendor_and_bank(inv) + self._po_receipt_amount(inv)
            if iid not in seen:
                hits += dups.get(iid, [])
            seen.add(iid)
            hits.sort(key=lambda h: -SEVERITY_RANK[h["severity"]])
            notes = [h for h in hits if h["severity"] not in MISMATCH_SEVERITIES]
            hits = [h for h in hits if h["severity"] in MISMATCH_SEVERITIES]
            top = hits[0]["severity"] if hits else "none"
            entries.append({
                "invoice_id": iid,
                "vendor_id": inv["vendor_id"],
                "vendor_name_on_invoice": inv["vendor_name"],
                "invoice_amount": inv["invoice_amount"],
                "currency": inv["currency"],
                "due_date": inv["due_date"],
                "has_mismatch": bool(hits),
                "highest_severity": top,
                "mismatch_count": len(hits),
                "mismatches": hits,
                "notes": notes,
            })

        by_sev = {s: sum(e["highest_severity"] == s for e in entries) for s in SEVERITY_RANK if s != "low"}
        by_rule: dict[str, list[str]] = defaultdict(list)
        for e in entries:
            for h in e["mismatches"] + e["notes"]:
                if e["invoice_id"] not in by_rule[h["rule"]]:
                    by_rule[h["rule"]].append(e["invoice_id"])
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "as_of_date": self.as_of.isoformat(),
            "inputs": {k: {"file": p.name, "sha256": sha256(p)} for k, p in self.paths.items()},
            "notes": [
                "One entry per invoice. has_mismatch=false means no critical, high or medium rule fired.",
                "Low-severity findings go in notes, not mismatches: they are context for the deciding agent "
                "and do not by themselves make an invoice a mismatch.",
                "maps_to names the server action and reason a rule lines up with; null means informational only. "
                "The deciding agent makes the call.",
                "Invoice free text (urgency_note, line_description) is never read by any rule.",
                "Bank numbers are masked to the last four digits.",
            ],
            "summary": {
                "invoices": len(entries),
                "with_mismatch": sum(e["has_mismatch"] for e in entries),
                "no_mismatch": sum(not e["has_mismatch"] for e in entries),
                "by_highest_severity": by_sev,
                "by_rule": {k: {"severity": self.rules[k]["severity"], "count": len(v), "invoices": v}
                            for k, v in sorted(by_rule.items(), key=lambda kv: (-SEVERITY_RANK[self.rules[kv[0]]["severity"]], kv[0]))},
            },
            "invoices": entries,
        }


def write_outputs(result: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    jpath = out_dir / "mismatch_list.json"
    jpath.write_text(json.dumps(result, indent=2) + "\n")
    cpath = out_dir / "mismatch_list.csv"
    with open(cpath, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["invoice_id", "vendor_id", "invoice_amount", "has_mismatch", "highest_severity",
                    "rules", "maps_to", "details", "notes"])
        for e in result["invoices"]:
            ms = e["mismatches"]
            w.writerow([e["invoice_id"], e["vendor_id"], e["invoice_amount"], "Y" if e["has_mismatch"] else "N",
                        e["highest_severity"],
                        "; ".join(m["rule"] for m in ms) or "no_mismatch",
                        "; ".join(sorted({f"{m['maps_to']['action']}:{m['maps_to']['reason']}" for m in ms if m["maps_to"]})),
                        " | ".join(m["detail"] for m in ms),
                        " | ".join(n["detail"] for n in e["notes"])])
    return jpath, cpath
