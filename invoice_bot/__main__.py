"""python -m invoice_bot [--as-of YYYY-MM-DD] [--out DIR]

Runs the two-node LangGraph graph (matching -> deciding) over the whole invoice batch.
Writes output/mismatch_list.json/.csv, output/decision_log.json/.csv and output/audit_log.jsonl.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date
from pathlib import Path

from deciding.agent import DEFAULT_AS_OF
from matching.matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, ROOT
from .graph import build_graph, initial_state


def main() -> None:
    ap = argparse.ArgumentParser(description="Invoice bot: matching agent -> deciding agent (LangGraph).")
    ap.add_argument("--as-of", type=date.fromisoformat, default=DEFAULT_AS_OF,
                    help=f"Run date for the batch (default {DEFAULT_AS_OF}, the sample batch's run date)")
    ap.add_argument("--invoices", type=Path, default=DEFAULT_INVOICES)
    ap.add_argument("--vendors", type=Path, default=DEFAULT_VENDORS)
    ap.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    ap.add_argument("--out", type=Path, default=ROOT / "output")
    ap.add_argument("--holds", type=Path, default=None,
                    help="Invoices already on hold (a previous decision_log.json or a holds file). They stay on hold.")
    a = ap.parse_args()
    state = asyncio.run(build_graph().ainvoke(initial_state(a.as_of, a.out, a.invoices, a.vendors, a.rules, a.holds)))
    m, s = state["mismatch_list"]["summary"], state["decision_log"]["summary"]
    print(f"matching: {m['invoices']} invoices, {m['with_mismatch']} with mismatches, {m['no_mismatch']} clean")
    print(f"deciding: {s['pay']} pay, {s['hold']} hold, {s['escalate']} escalate "
          f"(as of {state['decision_log']['as_of_date']}, {s['amount_scheduled']} USD scheduled)")
    print(f"  hold       {', '.join(s['hold_invoices'])}")
    print(f"  escalate   {', '.join(s['escalate_invoices'])}")
    if s["not_executed"]:
        print(f"  NOT EXECUTED: {', '.join(s['not_executed'])}")
    if s.get("already_held"):
        print(f"  already on hold, not re-decided: {', '.join(s['already_held'])}")
    if s["changed_by_server"]:
        print(f"  changed after server refusal: {', '.join(s['changed_by_server'])}")
    print(f"Wrote {a.out}/mismatch_list.*, decision_log.* and audit_log.jsonl")


if __name__ == "__main__":
    main()
